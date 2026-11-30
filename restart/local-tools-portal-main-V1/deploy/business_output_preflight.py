"""Convert synthetic business samples and preserve inspectable output evidence."""
from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pandas as pd
from openpyxl import Workbook, load_workbook
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from deploy.output_fixtures import completed_formula_template
from processors.bts_mark import generate_bts_mark_files
from processors.formula_simplifier import simplify_formula_workbook
from processors.label_splitter import build_label_index, resolve_label_selection, build_label_split_pdf_bytes
from processors.purchase_dispatch import office_converter_candidates, convert_office_file_to_pdf
from processors.purchase_inbound import PurchaseInboundContext, build_purchase_inbound_workbook_bytes


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run_preflight(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=False)
    converters = office_converter_candidates()
    require(bool(converters), "Office converter missing")
    source = output / "source"
    source.mkdir()
    pdfs = output / "pdf"
    pdfs.mkdir()
    report = {"synthetic_only": True, "converter": converters[0], "checks": {}}

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "汇总"
    sheet.append(["销售合同", "客户合同", "客户简称", "中文品名", "产品编号", "英文品名", "合同数量", "单箱", "箱数", "毛重", "长", "宽", "高", "备注"])
    sheet.append(["TEST-CONTRACT-040", "1234567", "TARGET 040", "验收样品", "87654321", "ACCEPTANCE SAMPLE", 120, 12, None, 4.5, 40, 30, 20, "BTS"])
    order = source / "synthetic-bts-orders.xlsx"
    workbook.save(order)
    workbook.close()
    marks, issues = generate_bts_mark_files(order, output / "bts")
    require(len(marks) == 1 and not issues, "BTS sample output count changed")
    mark = load_workbook(marks[0])
    sheet = mark.active
    require(sheet["C12"].value == "10", "BTS carton count changed")
    require("$A$3:$G$13" in str(sheet.print_area), "BTS print area changed")
    require(all(sheet[f"I{r}"].value for r in (4, 6, 8, 10, 12)), "BTS printing-height instructions missing")
    report["checks"]["bts"] = {"cartons": 10, "print_area": str(sheet.print_area), "merged_cells": sorted(str(r) for r in sheet.merged_cells.ranges), "instruction_colors": [str(sheet[f"I{r}"].font.color) for r in (4, 6, 8, 10, 12)]}
    mark.close()
    bts_pdf = convert_office_file_to_pdf(marks[0], pdfs, converters=converters)
    require(len(PdfReader(bts_pdf).pages) == 1, "BTS PDF must remain one page")

    formula_source = source / "synthetic-formula.xlsx"
    formula_source.write_bytes(completed_formula_template())
    simplified = simplify_formula_workbook(formula_source)
    formula = output / "synthetic-formula-simplified.xlsx"
    formula.write_bytes(simplified.workbook_bytes)
    recalculated = output / "recalculated"
    recalculated.mkdir()
    with tempfile.TemporaryDirectory(prefix="portal-formula-profile-") as profile:
        subprocess.run([converters[0], f"-env:UserInstallation={Path(profile).as_uri()}", "--headless", "--nologo", "--nofirststartwizard", "--norestore", "--convert-to", "xlsx", "--outdir", str(recalculated), str(formula)], check=True, capture_output=True, timeout=120)
    cached = load_workbook(recalculated / formula.name, data_only=True)
    errors = [cell.coordinate for row in cached.active for cell in row if cell.data_type == "e"]
    quote = next(cell for row in cached.active for cell in row if cell.value == "报价")
    value = cached.active.cell(quote.row, quote.column + 2).value
    require(not errors and isinstance(value, (float, int)) and math.isfinite(value) and value > 0, "Formula calculation did not produce a valid quoted value")
    report["checks"]["formula"] = {"quote_value": value, "error_cells": errors, "sheets": cached.sheetnames}
    cached.close()
    convert_office_file_to_pdf(formula, pdfs, converters=converters)

    context = PurchaseInboundContext(combined_df=pd.DataFrame([{"供应商": "验收工厂", "_booking_number": "TEST-BOOKING", "_style_or_keycode": "TEST-KEYCODE", "PoNo.": "1234567", "Order QTY": 120, "箱数": 10, "毛重": 45, "体积": 1.2, "中文品名": "验收样品"}]), booking_date=date(2026, 9, 14), booking_code="0914", supplier_rows=[{"供应商全称": "验收工厂", "供应商简称": "TEST"}], missing_suppliers=[])
    inbound = output / "synthetic-inbound.xlsx"
    inbound.write_bytes(build_purchase_inbound_workbook_bytes(context))
    book = load_workbook(inbound, data_only=True)
    require(book.active["H2"].value == 120 and book.active["I2"].value == 10, "Inbound quantities changed")
    report["checks"]["inbound"] = {"quantity": 120, "cartons": 10, "keycode": book.active["G2"].value}
    book.close()
    convert_office_file_to_pdf(inbound, pdfs, converters=converters)

    labels = source / "labels"
    labels.mkdir()
    label_pdf = labels / "synthetic-labels.pdf"
    draw = canvas.Canvas(str(label_pdf), pagesize=(300, 200))
    for code in ("11112222", "33334444", "11112222"):
        draw.drawString(20, 100, f"PO: 1234567 CPID: {code} Pack Size 1 X 12")
        draw.showPage()
    draw.save()
    index = build_label_index(labels)
    result = pdfs / "label-split.pdf"
    result.write_bytes(build_label_split_pdf_bytes(labels, index, resolve_label_selection(index, "11112222")))
    pages = PdfReader(result).pages
    require(len(pages) == 2 and all("11112222" in p.extract_text() and "33334444" not in p.extract_text() for p in pages), "Label split selected wrong pages")
    report["checks"]["labels"] = {"source_pages": 3, "output_pages": 2, "keycode": "11112222"}
    report["pdfs"] = [{"file": p.name, "pages": len(PdfReader(p).pages), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for p in sorted(pdfs.glob("*.pdf"))]
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.output_dir:
        report = run_preflight(args.output_dir.resolve())
    else:
        with tempfile.TemporaryDirectory(prefix="portal-business-output-") as temporary:
            report = run_preflight(Path(temporary) / "evidence")
    print(json.dumps({"business_output_preflight": "OK", "checks": sorted(report["checks"]), "pdf_pages": [p["pages"] for p in report["pdfs"]]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
