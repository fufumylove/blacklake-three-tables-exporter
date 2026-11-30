from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from processors.excel_header_merge import build_excel_header_merge_workbook_bytes


class ExcelHeaderMergeProcessorTest(unittest.TestCase):
    def test_merges_by_header_keeps_source_and_skips_formula_subtotals(self) -> None:
        with tempfile.TemporaryDirectory(prefix="excel-header-merge-test-") as tmpdir:
            root = Path(tmpdir)
            first_path = root / "KM DG.xlsx"
            second_path = root / "TG 1.13号.xlsx"
            generated_path = root / "合并结果.xlsx"
            self._write_first_workbook(first_path)
            self._write_second_workbook(second_path)
            self._write_second_workbook(generated_path)

            result = build_excel_header_merge_workbook_bytes([generated_path, first_path, second_path])

        self.assertEqual(result.source_count, 2)
        self.assertEqual(result.skipped_count, 1)
        self.assertEqual(result.merged_row_count, 3)

        workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        try:
            sheet = workbook["合并结果"]
            headers = [sheet.cell(1, column).value for column in range(1, sheet.max_column + 1)]
            rows = [
                [sheet.cell(row, column).value for column in range(1, sheet.max_column + 1)]
                for row in range(2, sheet.max_row + 1)
            ]
            merged_ranges = {str(cell_range) for cell_range in sheet.merged_cells.ranges}
            max_row = sheet.max_row
        finally:
            workbook.close()

        self.assertEqual(
            headers,
            [
                "Bank Reference",
                "Effective Date",
                "Buyer Program Name",
                "Payment Obligation",
                "Invoice Date",
                "空白表头",
                "Original Value",
                "Certified Value",
                "Rate",
                "来源",
            ],
        )
        self.assertEqual(max_row, 4)
        self.assertEqual(rows[0][0], "REF-1")
        self.assertEqual(rows[1][0], "REF-2")
        self.assertEqual(rows[2][0], "REF-3")
        self.assertEqual(rows[0][-1], "KM DG.xlsx")
        self.assertEqual(rows[2][-1], "TG 1.13号.xlsx")
        self.assertEqual(merged_ranges, {"F2:F3"})

    @staticmethod
    def _write_first_workbook(path: Path) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Sheet1"
        sheet.append(
            [
                "Bank Reference",
                "Effective Date",
                "Buyer Program Name",
                "Payment Obligation",
                "Invoice Date",
                None,
                "Original Value",
                "Certified Value",
                "Rate",
            ]
        )
        sheet.append(["REF-1", "2026-02-18", "AUKASGLO", "PO-1", "2025-11-17", "KM DG", 100, 100, "4.7%"])
        sheet.append(["REF-2", "2026-02-18", "AUKASGLO", "PO-2", "2025-11-17", None, 200, 200, "4.7%"])
        sheet.append([None, None, None, None, None, None, "=SUM(G2:G3)", None, None])
        sheet.merge_cells("F2:F3")
        sheet.column_dimensions["F"].width = 17
        workbook.save(path)
        workbook.close()

    @staticmethod
    def _write_second_workbook(path: Path) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Sheet1"
        sheet.append(
            [
                "Bank Reference",
                "Effective Date",
                "Buyer Program Name",
                "Payment Obligation",
                "Original Value",
                "Rate",
            ]
        )
        sheet.append(["REF-3", "2026-03-09", "Target BNP USD WKLY", "PO-3", 50, "4.8%"])
        workbook.save(path)
        workbook.close()


if __name__ == "__main__":
    unittest.main()
