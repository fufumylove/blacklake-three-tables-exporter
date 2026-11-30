from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from processors import (
    build_pdf_to_excel_output_files,
    build_pdf_to_excel_workbook_bytes,
    pdf_to_excel_archive_name,
    pdf_to_excel_output_name,
)


class PdfToExcelProcessorTest(unittest.TestCase):
    def test_extracts_pdf_to_single_sheet_workbook(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdf-to-excel-test-") as tmpdir:
            pdf_path = Path(tmpdir) / "sample.pdf"
            pdf_canvas = canvas.Canvas(str(pdf_path))
            pdf_canvas.drawString(72, 720, "PDF to Excel sample")
            pdf_canvas.drawString(72, 700, "Amount 123.45")
            pdf_canvas.save()

            workbook_bytes = build_pdf_to_excel_workbook_bytes(Path(tmpdir))

        workbook = load_workbook(io.BytesIO(workbook_bytes))
        self.assertEqual(workbook.sheetnames, ["Sheet1"])
        sheet = workbook["Sheet1"]
        values = [str(cell.value or "") for row in sheet.iter_rows() for cell in row]
        self.assertTrue(any("PDF to Excel sample" in value for value in values))
        self.assertTrue(any("Amount 123.45" in value for value in values))
        self.assertNotIn("目录", workbook.sheetnames)

    def test_customs_like_pdf_uses_merged_cells(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pdf-to-excel-customs-test-") as tmpdir:
            pdf_path = Path(tmpdir) / "222920250004982324.pdf"
            self._write_customs_like_pdf(pdf_path)

            output_files = build_pdf_to_excel_output_files(Path(tmpdir))

        self.assertEqual(len(output_files), 1)
        self.assertEqual(output_files[0].filename, "222920250004982324.xlsx")
        workbook = load_workbook(io.BytesIO(output_files[0].content))
        sheet = workbook["Sheet1"]
        self.assertEqual(workbook.sheetnames, ["Sheet1"])
        self.assertGreater(len(sheet.merged_cells.ranges), 10)
        self.assertEqual(sheet["A1"].value, "JG09")
        self.assertIn("中华人民共和国海关出口货物报关单", str(sheet["A3"].value))
        self.assertIn("商品序号", str(sheet["A13"].value))

    def test_output_name_uses_folder_hint(self) -> None:
        self.assertEqual(pdf_to_excel_output_name("订单 PDF"), "订单PDF.xlsx")
        self.assertEqual(pdf_to_excel_archive_name("订单 PDF"), "订单PDF_PDF转Excel.zip")

    @staticmethod
    def _write_customs_like_pdf(pdf_path: Path) -> None:
        page_height = 842
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=(595, page_height))
        pdf_canvas.setFont("STSong-Light", 8)

        def draw_at_top(x: float, top: float, text: str) -> None:
            pdf_canvas.drawString(x, page_height - top - 8, text)

        draw_at_top(39.5, 13, "JG09")
        draw_at_top(39.5, 27, "报关单证明第 1 次打印")
        draw_at_top(464.8, 27, "出口退税联")
        draw_at_top(49.5, 42, "主页")
        draw_at_top(163.6, 43, "中华人民共和国海关出口货物报关单")
        draw_at_top(105.2, 73, "预录入编号：E20250001658123697")
        draw_at_top(369.2, 73, "海关编号：222920250004982324")

        x_lines = [37.5, 161.69, 190.98, 220.25, 256.61, 292.96, 323.25, 353.54, 415.13, 454.51, 557.5]
        y_lines = [90, 118, 146, 174, 202, 230, 258, 286, 322, 334, 394, 446, 498, 510, 542, 566]
        for top in y_lines:
            y = page_height - top
            pdf_canvas.line(x_lines[0], y, x_lines[-1], y)
        for x in x_lines:
            pdf_canvas.line(x, page_height - y_lines[0], x, page_height - y_lines[-1])

        draw_at_top(39.5, 93, "出口口岸(2225)")
        draw_at_top(39.5, 109, "外港海关")
        draw_at_top(192.9, 93, "备案号")
        draw_at_top(325.2, 93, "出口日期")
        draw_at_top(456.5, 93, "申报日期")
        draw_at_top(39.5, 121, "境内收发货人(3352963782)")
        draw_at_top(192.9, 121, "运输方式")
        draw_at_top(39.7, 325, "商品序号")
        draw_at_top(87.1, 325, "商品编号")
        draw_at_top(140.3, 325, "商品名称、规格型号")
        draw_at_top(238.6, 325, "数量/单位")
        draw_at_top(303.2, 325, "数量及单位")
        draw_at_top(360.3, 325, "目的国(地区)")
        draw_at_top(426.8, 325, "单价")
        draw_at_top(469.7, 325, "总价")
        draw_at_top(507.6, 325, "币制")
        draw_at_top(535.9, 325, "征免")
        draw_at_top(53.7, 337, "1")
        draw_at_top(83.1, 337, "5806320000")
        draw_at_top(164.3, 337, "松紧带")
        draw_at_top(144.3, 357, "0|2|机织|25%胶丝")
        draw_at_top(222.6, 337, "法定数量/法定单位")
        draw_at_top(307.2, 337, "8.88千克")
        draw_at_top(372.3, 337, "柬埔寨")
        draw_at_top(426.8, 337, "0.04")
        draw_at_top(473.7, 337, "70")
        draw_at_top(509.6, 337, "USD")
        draw_at_top(39.5, 405, "税费征收情况")
        draw_at_top(39.5, 457, "录入员")
        draw_at_top(105.1, 457, "录入单位")
        draw_at_top(193.6, 457, "兹声明以上申报无讹并承担法律责任")
        draw_at_top(355.5, 457, "海关审单批注及放行日期（签章）")
        draw_at_top(39.5, 569, "Page 1 of 1")
        draw_at_top(475.5, 569, "打印日期：2026-07-01")
        pdf_canvas.save()


if __name__ == "__main__":
    unittest.main()
