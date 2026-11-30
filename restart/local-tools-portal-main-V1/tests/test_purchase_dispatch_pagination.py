from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook
from pypdf import PdfReader

from processors import purchase_dispatch as dispatch


TEMPLATE = Path(__file__).resolve().parents[1] / "tool_library/data/purchase_inbound/装车明细模板.xlsx"


def sample_group(count: int) -> dispatch.TlpGroup:
    return dispatch.TlpGroup(
        "TLP-TEST-001", "ALX1123TEST01", "测试供应商",
        [
            {
                "进仓编号": "ALX1123TEST01", "PO Number": f"PO{i:04d}",
                "Style number / Keycode": f"KC{i:04d}",
                "Booked Quantity": 80, "Booked Outter Package": 10,
                "Booked Volume": 0.8, "Booked Gross Weight": 20,
                "中文品名": "午餐包（大号 蓝色格子）", "Kmart Discharge Port": "MEL",
            }
            for i in range(1, count + 1)
        ],
    )


class PurchaseDispatchPaginationTests(unittest.TestCase):
    def test_workbook_preserves_records_totals_and_repeat_headings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "detail.xlsx"
            dispatch.write_detail_workbook(sample_group(31), TEMPLATE, path)
            workbook = load_workbook(path)
            self.addCleanup(workbook.close)
            self.assertEqual(workbook.sheetnames, [dispatch.SHEET2_NAME, "Sheet1汇总"])
            for sheet, start in [(workbook.worksheets[0], 8), (workbook.worksheets[1], 4)]:
                self.assertEqual(sheet.page_setup.orientation, "landscape")
                self.assertEqual(sheet.page_setup.fitToWidth, 1)
                self.assertEqual(sheet.page_setup.fitToHeight, 0)
                self.assertEqual(sheet.print_title_rows, f"$1:${start - 1}")
                self.assertEqual(sheet.row_breaks.count, 0)
                self.assertEqual(sheet.col_breaks.count, 0)
                po_column = 3
                self.assertEqual([sheet.cell(r, po_column).value for r in range(start, start + 31)],
                                 [f"PO{i:04d}" for i in range(1, 32)])
            self.assertEqual(workbook.worksheets[0]["F39"].value, 310)
            self.assertEqual(workbook.worksheets[1]["D35"].value, 310)
            self.assertIn("5.务必确保装车明细和预约数据一致",
                          [cell.value for row in workbook.worksheets[0] for cell in row])

    def test_pdf_fills_available_height_and_keeps_width_and_records(self):
        converters = dispatch.office_converter_candidates()
        if not converters:
            self.skipTest("LibreOffice is required for real PDF pagination checks")
        first_record_sizes = []
        table_bounds = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for count in (1, 15, 31, 46, 61):
                with self.subTest(count=count):
                    source = output / f"detail-{count}.xlsx"
                    dispatch.write_detail_workbook(sample_group(count), TEMPLATE, source)
                    pdf = dispatch.convert_office_file_to_pdf(source, output, converters=converters)
                    reader = PdfReader(pdf)
                    texts = [page.extract_text() for page in reader.pages]
                    # Each record appears once in the detail and once in the summary.
                    self.assertEqual(re.findall(r"PO\d{4}", "\n".join(texts)),
                                     [f"PO{i:04d}" for i in range(1, count + 1)] * 2)
                    self.assertEqual(sum("Booking(Destination)" in text for text in texts), 1)
                    for index, page in enumerate(reader.pages):
                        self.assertGreater(float(page.mediabox.width), float(page.mediabox.height))
                        self.assertIn("中文品名", texts[index].replace(" ", ""))
                    measurements = []
                    record_y = []
                    line_x = []
                    def capture(text, cm, tm, font, size):
                        if "PO0001" in text:
                            measurements.append(round(size * abs(cm[0]), 2))
                        if re.search(r"PO\d{4}", text):
                            record_y.append(float(tm[5]) * cm[3] + cm[5])
                    def capture_lines(operator, operands, cm, tm):
                        if operator in (b"m", b"l"):
                            line_x.append(float(operands[0]) * cm[0] + cm[4])
                    reader.pages[0].extract_text(visitor_text=capture, visitor_operand_before=capture_lines)
                    bounds = (round(min(line_x), 2), round(max(line_x), 2))
                    self.assertGreater(bounds[1] - bounds[0], float(reader.pages[0].mediabox.width) * 0.94)
                    table_bounds.append(bounds)
                    self.assertTrue(measurements)
                    first_record_sizes.append(measurements)
                    if count >= 31:
                        self.assertGreater(len(re.findall(r"PO\d{4}", texts[0])), 15)
                        # Full pages use the printable height, not just the top half.
                        self.assertLess(min(record_y), 100)
        self.assertTrue(all(value == first_record_sizes[0] for value in first_record_sizes))
        self.assertTrue(all(value == table_bounds[0] for value in table_bounds))


if __name__ == "__main__":
    unittest.main()
