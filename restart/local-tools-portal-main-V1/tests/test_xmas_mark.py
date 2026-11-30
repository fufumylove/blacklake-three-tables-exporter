from __future__ import annotations

import tempfile
import unittest
import importlib.util
from datetime import date
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

_MARK_TOOLS_SPEC = importlib.util.spec_from_file_location(
    "mark_tools_under_test",
    Path(__file__).resolve().parents[1] / "processors" / "mark_tools.py",
)
assert _MARK_TOOLS_SPEC is not None and _MARK_TOOLS_SPEC.loader is not None
_MARK_TOOLS = importlib.util.module_from_spec(_MARK_TOOLS_SPEC)
_MARK_TOOLS_SPEC.loader.exec_module(_MARK_TOOLS)
generate_cambodia_mark_files = _MARK_TOOLS.generate_cambodia_mark_files
generate_xmas_mark_files = _MARK_TOOLS.generate_xmas_mark_files


def _inflate_empty_tail(worksheet, row: int = 10000, column: int = 21) -> None:
    worksheet.cell(row=row, column=column).fill = PatternFill(fill_type="solid", fgColor="FFFFFF")


class XmasMarkGeneratorTest(unittest.TestCase):
    def test_custom_filename_builder_is_optional_and_normalizes_target(self) -> None:
        default_name = "SC-TG 987654#圣诞树 圣诞唛头（Target）.xlsx"
        values = {
            "delivery_date": date(2026, 7, 15),
            "sales_contract": "SC-TG",
            "customer_order": "PO-TG",
            "product_code": "345678 (987654)",
            "chinese_name": "圣诞树",
        }

        self.assertEqual(default_name, _MARK_TOOLS.custom_mark_output_name(default_name, values, None))
        self.assertEqual(
            ("delivery_date", "sales_contract", "customer_order", "product_code", "chinese_name"),
            _MARK_TOOLS.MARK_FILENAME_FIELD_KEYS,
        )
        self.assertEqual(
            "2026-07-15 PO-TG 圣诞树 柬埔寨圣诞唛头（TG）.xlsx",
            _MARK_TOOLS.custom_mark_output_name(
                default_name,
                values,
                ("delivery_date", "customer_order", "market", "chinese_name"),
                _MARK_TOOLS.mark_output_suffix("柬埔寨圣诞唛头", "Target"),
            ),
        )
        self.assertEqual(
            "PO-TG 圣诞树 040圣诞唛头（TG）.xlsx",
            _MARK_TOOLS.custom_mark_output_name(
                default_name,
                values,
                ("customer_order", "chinese_name"),
                _MARK_TOOLS.mark_output_suffix("040圣诞唛头", "TG"),
            ),
        )

    def test_cambodia_generator_uses_custom_filename_fields(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cambodia-mark-filename-test-") as tmpdir:
            root = Path(tmpdir)
            source_path = root / "orders.xlsx"
            output_dir = root / "outputs"

            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = "柬埔寨明细"
            worksheet.append(["交货日期", "英文品名", "箱数", "中文品名", "产品编号", "销售合同", "客户合同", "装量"])
            worksheet.append([date(2026, 7, 15), "STORAGE BOX", 10, "收纳盒", "123456", "SC-AU-01", "PO-AU", 12])
            workbook.save(source_path)

            generated, issues = generate_cambodia_mark_files(
                source_path,
                Path("tool_library/data/mark_tools/AU唛头范本.xlsx"),
                Path("tool_library/data/mark_tools/NZ唛头范本.xlsx"),
                output_dir,
                filename_fields=("delivery_date", "customer_order", "chinese_name"),
            )

            self.assertEqual([], issues)
            self.assertEqual(["2026-07-15 PO-AU 收纳盒 柬埔寨唛头（AU）.xlsx"], [path.name for path in generated])

    def test_mark_row_readers_ignore_inflated_empty_tail(self) -> None:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "汇总"
        worksheet.append(
            [
                "销售合同",
                "客户合同",
                "客户简称",
                "中文品名",
                "产品编号",
                "英文品名",
                "合同数量",
                "计量单位",
                "装量",
                "箱数",
                "长",
                "宽",
                "高",
                "净重",
                "毛重",
                "体积",
            ]
        )
        worksheet.append(["SC-AU-01", "PO-AU", "HOME017", "收纳盒", "123456", "STORAGE BOX", 120, "PCS", 12, 10, 55, 26, 20, 3.5, 4.3, 0.1])
        worksheet.append(["SC-NZ-02-NZ", "PO-NZ", "HOME017", "挂饰", "234567", "HANGING DECOR", 72, "PCS", 6, 12, 40, 20, 18, 2.1, 2.8, 0.08])
        _inflate_empty_tail(worksheet)

        header_row, columns = _MARK_TOOLS.find_header_mapping(worksheet)
        rows = list(_MARK_TOOLS.iter_christmas_order_rows(worksheet, header_row, columns, blank_row_stop=2))

        self.assertEqual(10000, worksheet.max_row)
        self.assertEqual([2, 3], [row_index for row_index, _ in rows])

        standard_workbook = Workbook()
        standard_sheet = standard_workbook.active
        standard_sheet.append(
            [
                "销售合同",
                "客户合同",
                "客户简称",
                "中文品名",
                "产品编号",
                "英文品名",
                "合同数量",
                "单箱",
                "毛重",
                "长",
                "宽",
                "高",
            ]
        )
        standard_sheet.append(["SC-AU-01", "PO-AU", "KMART017", "收纳盒", "123456", "STORAGE BOX", 120, 12, 4.3, 55, 26, 20])
        standard_sheet.append(["SC-TG-02", "PO-TG", "TARGET017", "挂饰", "234567", "HANGING DECOR", 72, 6, 2.8, 40, 20, 18])
        _inflate_empty_tail(standard_sheet)

        standard_header_row, standard_columns = _MARK_TOOLS.find_standard_header_mapping(standard_sheet)
        standard_rows = list(_MARK_TOOLS.iter_standard_mark_rows(standard_sheet, standard_header_row, standard_columns, blank_row_stop=2))

        self.assertEqual(10000, standard_sheet.max_row)
        self.assertEqual([2, 3], [row_index for row_index, _ in standard_rows])

        cambodia_workbook = Workbook()
        cambodia_sheet = cambodia_workbook.active
        cambodia_sheet.append(["英文品名", "箱数", "中文品名", "产品编号", "销售合同", "毛重", "宽", "客户合同", "高", "单箱", "净重", "长"])
        cambodia_sheet.append(["STORAGE BOX", 10, "收纳盒", "123456", "SC-AU-01", 4.3, 26, "PO-AU", 20, 12, 3.5, 55])
        _inflate_empty_tail(cambodia_sheet)

        cambodia_header_row, cambodia_columns = _MARK_TOOLS.find_cambodia_header_mapping(cambodia_sheet)
        cambodia_rows = list(_MARK_TOOLS.iter_cambodia_mark_rows(cambodia_sheet, cambodia_header_row, cambodia_columns, blank_row_stop=2))

        self.assertEqual(10000, cambodia_sheet.max_row)
        self.assertEqual([2], [row_index for row_index, _ in cambodia_rows])
        self.assertEqual("SC-AU-01", cambodia_rows[0][1]["sales_contract"])
        self.assertEqual("STORAGE BOX", cambodia_rows[0][1]["english_name"])

    def test_generates_cambodia_templates_from_header_names(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cambodia-mark-test-") as tmpdir:
            root = Path(tmpdir)
            source_path = root / "orders.xlsx"
            output_dir = root / "outputs"

            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = "柬埔寨明细"
            worksheet.append(["英文品名", "箱数", "中文品名", "产品编号", "销售合同", "毛重", "宽", "客户合同", "高", "装量", "净重", "长"])
            worksheet.append(["STORAGE BOX", 10, "收纳盒", "123456", "SC-AU-01", 4.3, 26, "PO-AU", 20, 12, 3.5, 55])
            worksheet.append(["HANGING DECOR", 12, "挂饰", "234567", "SC-NZ-02-NZ", 2.8, 20, "PO-NZ", 18, 6, 2.1, 40])
            workbook.save(source_path)

            generated, issues = generate_cambodia_mark_files(
                source_path,
                Path("tool_library/data/mark_tools/AU唛头范本.xlsx"),
                Path("tool_library/data/mark_tools/NZ唛头范本.xlsx"),
                output_dir,
            )

            self.assertEqual([], issues)
            self.assertEqual(2, len(generated))

            outputs = {path.name.split("（")[-1].split("）")[0]: path for path in generated}
            au = load_workbook(outputs["AU"]).active
            nz = load_workbook(outputs["NZ"]).active

            self.assertIn("PO-AU", au["A10"].value)
            self.assertIn("123456", au["A11"].value)
            self.assertIn("STORAGE BOX", au["A12"].value)
            self.assertFalse(bool(au["A12"].alignment.wrap_text))
            self.assertTrue(bool(au["A12"].alignment.shrink_to_fit))
            self.assertIn("12pcs only", au["A13"].value)
            self.assertIn("10", au["A15"].value)
            self.assertIsNone(au["C15"].value)
            self.assertIn("4.3 KGS", au["E10"].value)
            self.assertIn("3.5 KGS", au["E11"].value)
            self.assertEqual("D:55×26×20CMS", au["E12"].value)
            self.assertIn("PO-NZ", nz["A10"].value)
            self.assertIn("234567", nz["A11"].value)

    def test_generates_home_templates_without_changing_title_bar(self) -> None:
        with tempfile.TemporaryDirectory(prefix="xmas-mark-test-") as tmpdir:
            root = Path(tmpdir)
            source_path = root / "orders.xlsx"
            output_dir = root / "outputs"

            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = "汇总"
            worksheet.append(
                [
                    "销售合同",
                    "客户合同",
                    "客户简称",
                    "中文品名",
                    "产品编号",
                    "英文品名",
                    "合同数量",
                    "计量单位",
                    "装量",
                    "箱数",
                    "长",
                    "宽",
                    "高",
                    "净重",
                    "毛重",
                    "体积",
                ]
            )
            worksheet.append(["SC-AU-01", "PO-AU", "HOME017", "收纳盒", "123456", "STORAGE BOX", 120, "PCS", 12, 10, 55, 26, 20, 3.5, 4.3, 0.1])
            worksheet.append(["SC-NZ-02-NZ", "PO-NZ", "HOME017", "挂饰", "234567", "HANGING DECOR", 72, "PCS", 6, 12, 40, 20, 18, 2.1, 2.8, 0.08])
            worksheet.append(["SC-TG-03-TG", "PO-TG", "TARGET017", "圣诞树", "345678 (987654)", "CHRISTMAS\nTREE", 45, "PCS", 5, 9, 60, 30, 25, 4.0, 5.2, 0.2])
            workbook.save(source_path)

            generated, issues = generate_xmas_mark_files(
                source_path,
                Path("tool_library/data/mark_tools/圣诞唛头AU范本.xlsx"),
                Path("tool_library/data/mark_tools/圣诞唛头NZ范本.xlsx"),
                Path("tool_library/data/mark_tools/圣诞唛头TG范本.xlsx"),
                output_dir,
            )

            self.assertEqual([], issues)
            self.assertEqual(3, len(generated))
            self.assertTrue(all("040部门圣诞唛头" in path.name for path in generated))

            outputs = {path.name.split("（")[-1].split("）")[0]: path for path in generated}
            au = load_workbook(outputs["AU"]).active
            nz = load_workbook(outputs["NZ"]).active
            tg = load_workbook(outputs["TG"]).active

            self.assertEqual("CHRISTMAS  HOME", au["A6"].value)
            self.assertEqual("CHRISTMAS  HOME", au["D6"].value)
            self.assertEqual("CHRISTMAS  HOME", tg["A6"].value)
            self.assertEqual("CHRISTMAS  HOME", tg["D6"].value)
            self.assertEqual("AU", au["B10"].value)
            self.assertEqual("NZ", nz["B10"].value)
            self.assertEqual("AU", tg["B10"].value)
            self.assertEqual("DEPARTMENT NO.:017", au["B11"].value)
            self.assertEqual("ORDER NO.:PO-AU", au["B12"].value)
            self.assertEqual("KEYCODE:123456", au["B13"].value)
            self.assertEqual("BRIEF PRODUCT DESCRIPTION:STORAGE BOX", au["B14"].value)
            self.assertFalse(bool(au["B14"].alignment.wrap_text))
            self.assertTrue(bool(au["B14"].alignment.shrink_to_fit))
            self.assertEqual("QTY ISSUE PACK:12pcs Only", au["B15"].value)
            self.assertEqual("QTY SHIPPER PACK:12pcs Only", au["B16"].value)
            self.assertRegex(str(au["B17"].value), r"CARTON NO\.:\s+OF 10$")
            self.assertEqual("GRS.WT.: 4.3 KGS", au["E12"].value)
            self.assertEqual("D:55×26×20CMS", au["E13"].value)
            self.assertEqual("KEYCODE:987654", tg["B13"].value)
            self.assertEqual("BRIEF PRODUCT DESCRIPTION:CHRISTMAS TREE", tg["B14"].value)
            self.assertFalse(bool(tg["B14"].alignment.wrap_text))
            self.assertTrue(bool(tg["B14"].alignment.shrink_to_fit))
            self.assertRegex(str(tg["B15"].value), r"CARTON NO\.:\s+OF 9$")


if __name__ == "__main__":
    unittest.main()
