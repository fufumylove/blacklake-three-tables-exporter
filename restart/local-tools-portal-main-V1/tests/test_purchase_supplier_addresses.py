from __future__ import annotations

import importlib.util
import io
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from openpyxl import Workbook, load_workbook

_SUPPLIER_ADDRESSES_SPEC = importlib.util.spec_from_file_location(
    "purchase_supplier_addresses_under_test",
    Path(__file__).resolve().parents[1] / "processors" / "purchase_supplier_addresses.py",
)
assert _SUPPLIER_ADDRESSES_SPEC is not None and _SUPPLIER_ADDRESSES_SPEC.loader is not None
_SUPPLIER_ADDRESSES = importlib.util.module_from_spec(_SUPPLIER_ADDRESSES_SPEC)
sys.modules["purchase_supplier_addresses_under_test"] = _SUPPLIER_ADDRESSES
_SUPPLIER_ADDRESSES_SPEC.loader.exec_module(_SUPPLIER_ADDRESSES)
SupplierAddressBookRow = _SUPPLIER_ADDRESSES.SupplierAddressBookRow
fill_production_task_supplier_addresses = _SUPPLIER_ADDRESSES.fill_production_task_supplier_addresses
load_supplier_address_rows = _SUPPLIER_ADDRESSES.load_supplier_address_rows
update_supplier_address_book = _SUPPLIER_ADDRESSES.update_supplier_address_book


def _force_dimension_a1(path: Path) -> None:
    output_path = path.with_suffix(".rewritten.xlsx")
    with zipfile.ZipFile(path, "r") as source_archive:
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as target_archive:
            for member in source_archive.infolist():
                data = source_archive.read(member.filename)
                if member.filename.startswith("xl/worksheets/") and member.filename.endswith(".xml"):
                    data = re.sub(rb'<dimension ref="[^"]+"', b'<dimension ref="A1"', data, count=1)
                target_archive.writestr(member, data)
    output_path.replace(path)


def _zip_member(path_or_bytes: Path | bytes, member_name: str) -> bytes:
    source = io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, bytes) else path_or_bytes
    with zipfile.ZipFile(source, "r") as archive:
        return archive.read(member_name)


def _merge_cells_fragment(sheet_xml: bytes) -> bytes:
    match = re.search(rb"<mergeCells\b.*?</mergeCells>", sheet_xml, re.DOTALL)
    return match.group(0) if match else b""


class PurchaseSupplierAddressesTest(unittest.TestCase):
    def test_fills_fixed_production_task_template_address_column(self) -> None:
        with tempfile.TemporaryDirectory(prefix="purchase-supplier-fixed-address-test-") as tmpdir:
            tmp_path = Path(tmpdir)
            task_path = tmp_path / "生产任务单-供应商信息.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = "Sheet0"
            worksheet["B23"] = "序号"
            worksheet["D23"] = "物料编码"
            worksheet["AI23"] = "体积/m³"
            worksheet["AJ23"] = "供应商"
            worksheet["AM23"] = "供应商地址"
            worksheet["B24"] = 1
            worksheet["D24"] = "A00217"
            worksheet["AJ24"] = "浙江奇龙塑胶有限公司"
            worksheet["B30"] = "序号"
            worksheet["D30"] = "物料编码"
            worksheet["AI30"] = "体积/m³"
            worksheet["AJ30"] = "供应商"
            worksheet["AM30"] = "供应商地址"
            worksheet["B31"] = 2
            worksheet["D31"] = "X00418"
            worksheet["AJ31"] = "宁波融怡印刷包装有限公司"
            worksheet.merge_cells("AM24:AN24")
            worksheet.merge_cells("AM31:AN31")
            workbook.save(task_path)
            workbook.close()
            _force_dimension_a1(task_path)

            result = fill_production_task_supplier_addresses(
                task_path,
                [
                    SupplierAddressBookRow("浙江奇龙塑胶有限公司", "东阳市南市街道办事处南峰"),
                    SupplierAddressBookRow("宁波融怡印刷包装有限公司", "宁波东钱湖旅游度假区工业区（黄隘村）"),
                ],
            )
            self.assertEqual(result.header_block_count, 2)
            self.assertEqual(result.updated_count, 2)

            with zipfile.ZipFile(task_path, "r") as original_archive:
                with zipfile.ZipFile(io.BytesIO(result.workbook_bytes), "r") as output_archive:
                    self.assertEqual(original_archive.read("xl/styles.xml"), output_archive.read("xl/styles.xml"))
                    self.assertEqual(original_archive.read("xl/workbook.xml"), output_archive.read("xl/workbook.xml"))

            original_sheet_xml = _zip_member(task_path, "xl/worksheets/sheet1.xml")
            output_sheet_xml = _zip_member(result.workbook_bytes, "xl/worksheets/sheet1.xml")
            self.assertEqual(_merge_cells_fragment(original_sheet_xml), _merge_cells_fragment(output_sheet_xml))
            self.assertRegex(output_sheet_xml, rb'<mergeCell ref="AM24:AN24"\s*/>')

            output_workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=True)
            try:
                output_sheet = output_workbook["Sheet0"]
                self.assertIsNone(output_sheet["AK24"].value)
                self.assertIsNone(output_sheet["AL24"].value)
                self.assertEqual(output_sheet["AM24"].value, "东阳市南市街道办事处南峰")
                self.assertEqual(output_sheet["AM31"].value, "宁波东钱湖旅游度假区工业区（黄隘村）")
            finally:
                output_workbook.close()

    def test_updates_address_book_and_fills_repeated_task_headers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="purchase-supplier-address-test-") as tmpdir:
            tmp_path = Path(tmpdir)
            address_source = tmp_path / "供应商列表.xlsx"
            address_workbook = Workbook()
            address_sheet = address_workbook.active
            address_sheet.title = "供应商"
            address_sheet.append(["供应商编码", "公司名称", "禁用状态", "详细地址"])
            address_sheet.append(["S001", "浙江奇龙塑胶有限公司", "否", "浙江省台州市路桥区"])
            address_sheet.append(["S002", "东钱湖度假区永峰印刷厂", "否", "宁波市东钱湖工业区"])
            address_sheet.append(["S003", "空地址供应商", "否", ""])
            address_workbook.save(address_source)
            address_workbook.close()
            _force_dimension_a1(address_source)

            book_path = tmp_path / "供应商地址维护表.xlsx"
            update_result = update_supplier_address_book(book_path, address_source)
            self.assertEqual(update_result.imported_count, 2)
            self.assertEqual(update_result.skipped_count, 1)
            self.assertEqual(update_result.added_count, 2)

            rows = load_supplier_address_rows(book_path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].supplier_name, "浙江奇龙塑胶有限公司")

            task_path = tmp_path / "生产任务单.xlsx"
            task_workbook = Workbook()
            task_sheet = task_workbook.active
            task_sheet.title = "Sheet0"
            task_sheet.append(["标题"])
            task_sheet.append(["序号", "物料编码", "供应商", "供应商地址"])
            task_sheet.append([1, "A001", "浙江奇龙塑胶有限公司", ""])
            task_sheet.append([2, "A002", "未维护供应商", ""])
            task_sheet.append(["编号"])
            task_sheet.append(["序号", "物料编码", "供应商", "供应商地址"])
            task_sheet.append([3, "X001", "东钱湖度假区永峰印刷厂", "旧地址"])
            task_workbook.save(task_path)
            task_workbook.close()
            _force_dimension_a1(task_path)

            result = fill_production_task_supplier_addresses(task_path, rows)
            self.assertEqual(result.header_block_count, 2)
            self.assertEqual(result.supplier_row_count, 3)
            self.assertEqual(result.updated_count, 2)
            self.assertEqual(result.matched_supplier_count, 2)
            self.assertEqual(result.missing_suppliers, ["未维护供应商"])

            output_workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=True)
            try:
                output_sheet = output_workbook["Sheet0"]
                self.assertEqual(output_sheet["D3"].value, "浙江省台州市路桥区")
                self.assertEqual(output_sheet["D4"].value, None)
                self.assertEqual(output_sheet["D7"].value, "宁波市东钱湖工业区")
            finally:
                output_workbook.close()


if __name__ == "__main__":
    unittest.main()
