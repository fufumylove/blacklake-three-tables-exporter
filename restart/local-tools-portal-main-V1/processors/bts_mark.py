"""BTS carton marks using the existing order-summary input contract."""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

from openpyxl import load_workbook
from portal_tools.run_events import NoBusinessResult

from .mark_tools import (
    christmas_carton_count, clean_text, custom_mark_output_name,
    first_keycode_digits, fmt_dim, fmt_intlike, iter_christmas_order_rows,
    last_three_digits_padded, mark_output_suffix, normalize_header_key, sanitize_filename,
    select_christmas_order_sheet, set_single_line_cell,
    single_line_text, target_keycode, unique_path,
)


BTS_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "tool_library/data/mark_tools/BTS唛头范本.xlsx"
BTS_KMART_TEMPLATE_PATH = BTS_TEMPLATE_PATH.with_name("BTS唛头范本-Kmart.xlsx")


def bts_templates_ready() -> bool:
    return BTS_TEMPLATE_PATH.is_file() and BTS_KMART_TEMPLATE_PATH.is_file()


def bts_market(data: dict) -> str:
    # Same customer/contract precedence as generate_standard_mark_files.
    if "KMART" in clean_text(data.get("customer_short")).upper():
        return "NZ" if "NZ" in clean_text(data.get("sales_contract")).upper() else "AU"
    return "TG"


def generate_bts_mark_files(
    input_path: Path,
    output_dir: Path,
    filename_fields: Iterable[str] | None = None,
    *,
    template_path: Path = BTS_TEMPLATE_PATH,
    kmart_template_path: Path = BTS_KMART_TEMPLATE_PATH,
) -> tuple[list[Path], list[str]]:
    if input_path.suffix.lower() not in {".xlsx", ".xlsm", ".xltx"}:
        raise ValueError("BTS唛头请上传 .xlsx / .xlsm / .xltx 格式的订单汇总表。")
    workbook = load_workbook(input_path, data_only=True)
    outputs: list[Path] = []
    issues: list[str] = []
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        try:
            worksheet, header_row, columns = select_christmas_order_sheet(workbook)
        except ValueError as exc:
            raise ValueError(str(exc).replace("圣诞唛头", "BTS唛头")) from exc
        remarks_columns = [cell.column for cell in worksheet[header_row]
                           if normalize_header_key(cell.value) == "备注"]
        if not remarks_columns:
            raise ValueError("BTS唛头数据表缺少“备注”列，请保留原表的备注列。")
        remarks_column = remarks_columns[-1]
        for row_index, data in iter_christmas_order_rows(worksheet, header_row, columns):
            if "BTS" not in clean_text(worksheet.cell(row_index, remarks_column).value).upper():
                continue
            missing = [label for key, label in (
                ("sales_contract", "销售合同"), ("product_code", "产品编号"),
                ("customer_order", "客户合同"), ("english_name", "英文品名"),
            ) if not clean_text(data.get(key))]
            if missing:
                issues.append(f"第 {row_index} 行缺少{'、'.join(missing)}，已跳过。")
                continue
            market = bts_market(data)
            if market != "TG" and not clean_text(data.get("pieces_each")):
                issues.append(f"第 {row_index} 行缺少单箱装量，无法填写 Kmart 的装箱数量，已跳过。")
                continue
            keycode = target_keycode(data["product_code"]) if market == "TG" else first_keycode_digits(data["product_code"])
            carton_count = christmas_carton_count(data)
            if not carton_count:
                issues.append(f"第 {row_index} 行缺少箱数，且无法用合同数量和单箱装量计算，已跳过。")
                continue
            missing_optional = [label for key, label in (("gross_weight", "毛重"), ("length", "长"), ("width", "宽"), ("height", "高")) if not clean_text(data.get(key))]
            if missing_optional:
                issues.append(f"第 {row_index} 行缺少{'、'.join(missing_optional)}，对应位置已留空，请补齐后打印。")
            mark = load_workbook(template_path if market == "TG" else kmart_template_path)
            try:
                sheet = mark.active
                values = {
                    "A6": "ANKO", "E6": "ANKO", "A7": "NZ" if market == "NZ" else "AU",
                    "E7": "NZ" if market == "NZ" else "AU",
                    "A8": f"DEPARTMENT NO.:{last_three_digits_padded(data.get('customer_short'))}",
                    "B9": fmt_intlike(data["customer_order"]),
                    "A10": f"KEYCODE:{keycode}",
                    "A11": f"DESCRIPTION:{single_line_text(data['english_name'])}",
                    "C12": carton_count,
                    "E9": f"GRS.WT.: {fmt_dim(data.get('gross_weight'))} KGS",
                    "E10": "D:" + "×".join(fmt_dim(data.get(k)) for k in ("length", "width", "height")) + "CMS",
                }
                if market != "TG":
                    # Kmart's header is one row lower and includes two pack lines.
                    values = {
                        "A7": "ANKO", "E7": "ANKO", "A8": market, "E8": market,
                        "A9": values["A8"], "B10": values["B9"],
                        "A11": values["A10"], "A12": values["A11"],
                        "A13": f"QTY ISSUE PACK:{fmt_intlike(data['pieces_each'])}pcs Only",
                        "A14": f"QTY SHIPPER PACK: {fmt_intlike(data['pieces_each'])}pcs Only",
                        "C15": carton_count, "E10": values["E9"], "E11": values["E10"],
                    }
                for address, value in values.items():
                    set_single_line_cell(sheet, address, value)
                    # Treat spreadsheet input as literal text, including a leading '='.
                    sheet[address].data_type = "s"
                default_name = f"{clean_text(data['sales_contract'])} {keycode}#{clean_text(data.get('chinese_name'))} BTS唛头（{market}）.xlsx"
                name = custom_mark_output_name(default_name, data, filename_fields, mark_output_suffix("BTS唛头", market))
                path = unique_path(output_dir, sanitize_filename(name))
                mark.save(path)
                outputs.append(path)
            finally:
                mark.close()
    finally:
        workbook.close()
    if not outputs:
        if issues:
            raise ValueError("；".join(issues[:3]))
        raise NoBusinessResult("备注列中没有找到包含 BTS 的有效数据行。")
    return outputs, issues
