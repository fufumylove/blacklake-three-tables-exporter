from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font

from .customs_pdf_utils import split_pdf_into_declarations


def _strip_empty_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if line.strip())


def _to_float(num_str: str | None):
    if not num_str:
        return None
    s = str(num_str).strip()
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    try:
        return float(s)
    except Exception:
        return None


def _split_qty_and_unit(qtyunit: str):
    if not qtyunit:
        return None, ""

    s = str(qtyunit).strip().replace("\u00A0", " ")
    s = re.sub(r"\s+", " ", s)

    match = re.match(
        r"^\s*([+-]?(?:\d{1,3}(?:,\d{3})*|\d+)?(?:\.\d+)?|\.\d+)\s*([^\d\s].*)?\s*$",
        s,
    )
    if match:
        return _to_float(match.group(1)), (match.group(2) or "").strip()

    fallback = re.search(r"([+-]?(?:\d{1,3}(?:,\d{3})*|\d+)?(?:\.\d+)?|\.\d+)", s)
    if fallback:
        return _to_float(fallback.group(1)), (s[fallback.end() :] or "").strip()

    return None, s


def _extract_items(full_text: str) -> list[dict[str, object]]:
    text = _strip_empty_lines(full_text)
    item_pattern = re.compile(
        r"(?m)^\s*(?P<seq>\d{1,3})\s+"
        r"(?P<code>\d{8,13})\s+"
        r"(?P<name>[^\n]+?)\s+"
        r"法定数量/法定单位\s+"
        r"(?P<qtyunit>[^\s\n]+)\s+"
        r"(?P<country>[^\s]+)\s+"
        r"(?P<unitprice>[0-9.]+)\s+"
        r"(?P<totalprice>[0-9.]+)\s+"
        r"(?P<currency>[A-Z]{3})\b"
    )

    matches = list(item_pattern.finditer(text))
    items: list[dict[str, object]] = []

    for index, match in enumerate(matches):
        name = match.group("name").strip()
        qty_main = match.group("qtyunit").strip()
        unit_price = _to_float(match.group("unitprice"))
        total_price = _to_float(match.group("totalprice"))

        block_start = match.end()
        block_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        block = text[block_start:block_end]

        declared_match = re.search(r"申报数量/申报单位\s*([^\n]+)", block)
        qty_final = declared_match.group(1).strip() if declared_match else qty_main
        qty_value, qty_unit = _split_qty_and_unit(qty_final)

        items.append(
            {
                "商品品名": name,
                "数量数值": qty_value,
                "数量单位": qty_unit,
                "单价": unit_price,
                "总金额": total_price,
            }
        )

    return items


def _natural_sort_key(path: Path):
    parts = re.split(r"(\d+)", path.name.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def _to_number(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except Exception:
        return None


def _autosize_worksheet(worksheet) -> None:
    for column_cells in worksheet.columns:
        max_len = 0
        for cell in column_cells:
            if cell.value is None:
                continue
            max_len = max(max_len, len(str(cell.value)))
        worksheet.column_dimensions[column_cells[0].column_letter].width = min(max(max_len + 2, 10), 60)


def _write_sheet(worksheet, headers, rows) -> None:
    worksheet.append(headers)
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        worksheet.append(row)
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    _autosize_worksheet(worksheet)


def customs_output_name(folder_name: str) -> str:
    return f"{folder_name}_海关单导出_汇总.xlsx"


def build_customs_workbook_bytes(pdf_dir: Path) -> bytes:
    pdf_files = sorted(
        [path for path in pdf_dir.iterdir() if path.is_file() and path.suffix.lower() == ".pdf" and not path.name.startswith("._")],
        key=_natural_sort_key,
    )
    if not pdf_files:
        raise ValueError("没有收到 PDF 文件。")

    all_rows: list[dict[str, object]] = []
    for pdf_path in pdf_files:
        try:
            declarations = split_pdf_into_declarations(pdf_path)

            if not declarations:
                all_rows.append(
                    {
                        "文件名": pdf_path.name,
                        "出口日期": "",
                        "商品品名": "【PDF 未提取到有效文本】",
                        "数量数值": None,
                        "数量单位": "",
                        "单价": None,
                        "总金额": None,
                        "海关编号": "",
                        "合同号": "",
                    }
                )
                continue

            for declaration in declarations:
                declaration_text = str(declaration.get("text", "") or "")
                export_date = str(declaration.get("export_date", "") or "")
                customs_no = str(declaration.get("customs_no", "") or "")
                contract_no = str(declaration.get("contract_no", "") or "")
                items = _extract_items(declaration_text)

                if items:
                    for item in items:
                        all_rows.append(
                            {
                                "文件名": pdf_path.name,
                                "出口日期": export_date,
                                "商品品名": item.get("商品品名", ""),
                                "数量数值": item.get("数量数值"),
                                "数量单位": item.get("数量单位", ""),
                                "单价": item.get("单价"),
                                "总金额": item.get("总金额"),
                                "海关编号": customs_no,
                                "合同号": contract_no,
                            }
                        )
                else:
                    all_rows.append(
                        {
                            "文件名": pdf_path.name,
                            "出口日期": export_date,
                            "商品品名": "【未匹配到商品明细】",
                            "数量数值": None,
                            "数量单位": "",
                            "单价": None,
                            "总金额": None,
                            "海关编号": customs_no,
                            "合同号": contract_no,
                        }
                    )
        except Exception as exc:
            all_rows.append(
                {
                    "文件名": pdf_path.name,
                    "出口日期": "",
                    "商品品名": f"【解析失败】{exc}",
                    "数量数值": None,
                    "数量单位": "",
                    "单价": None,
                    "总金额": None,
                    "海关编号": "",
                    "合同号": "",
                }
            )

    summary_map: dict[tuple[str, str], dict[str, object]] = {}
    for row in all_rows:
        item_name = str(row.get("商品品名", "") or "")
        if item_name.startswith("【"):
            continue
        qty_unit = str(row.get("数量单位", "") or "")
        key = (item_name, qty_unit)
        entry = summary_map.setdefault(
            key,
            {"数量合计": 0.0, "总金额合计": 0.0, "单价列表": [], "文件集合": set(), "明细行数": 0},
        )
        qty_val = _to_number(row.get("数量数值"))
        total_val = _to_number(row.get("总金额"))
        price_val = _to_number(row.get("单价"))
        if qty_val is not None:
            entry["数量合计"] = float(entry["数量合计"]) + qty_val
        if total_val is not None:
            entry["总金额合计"] = float(entry["总金额合计"]) + total_val
        if price_val is not None:
            entry["单价列表"].append(price_val)
        entry["文件集合"].add(str(row.get("文件名", "") or ""))
        entry["明细行数"] = int(entry["明细行数"]) + 1

    workbook = Workbook()
    detail_sheet = workbook.active
    detail_sheet.title = "汇总"
    detail_headers = ["文件名", "出口日期", "商品品名", "数量数值", "数量单位", "单价", "总金额", "海关编号", "合同号"]
    detail_rows = [
        [
            row.get("文件名"),
            row.get("出口日期"),
            row.get("商品品名"),
            row.get("数量数值"),
            row.get("数量单位"),
            row.get("单价"),
            row.get("总金额"),
            row.get("海关编号"),
            row.get("合同号"),
        ]
        for row in all_rows
    ]
    _write_sheet(detail_sheet, detail_headers, detail_rows)

    summary_sheet = workbook.create_sheet("品名汇总")
    summary_headers = ["商品品名", "数量单位", "数量合计", "总金额合计", "平均单价", "涉及文件数", "明细行数"]
    summary_rows = []
    for item_name, qty_unit in sorted(summary_map.keys(), key=lambda x: (x[0], x[1])):
        entry = summary_map[(item_name, qty_unit)]
        prices = entry["单价列表"]
        avg_price = sum(prices) / len(prices) if prices else None
        summary_rows.append(
            [item_name, qty_unit, entry["数量合计"], entry["总金额合计"], avg_price, len(entry["文件集合"]), entry["明细行数"]]
        )
    _write_sheet(summary_sheet, summary_headers, summary_rows)

    for worksheet, money_columns in ((detail_sheet, ["D", "F", "G"]), (summary_sheet, ["C", "D", "E"])):
        for column_name in money_columns:
            for cell in worksheet[column_name][1:]:
                if isinstance(cell.value, (int, float)):
                    cell.number_format = "#,##0.00"

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
