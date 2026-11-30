from __future__ import annotations

import importlib.util
import sys
import zipfile
import unittest
import tempfile
from datetime import datetime
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.table import Table, TableColumn, TableStyleInfo

_SUPPLIER_SPLIT_SPEC = importlib.util.spec_from_file_location(
    "purchase_supplier_split_under_test",
    Path(__file__).resolve().parents[1] / "processors" / "purchase_supplier_split.py",
)
assert _SUPPLIER_SPLIT_SPEC is not None and _SUPPLIER_SPLIT_SPEC.loader is not None
_SUPPLIER_SPLIT = importlib.util.module_from_spec(_SUPPLIER_SPLIT_SPEC)
sys.modules["purchase_supplier_split_under_test"] = _SUPPLIER_SPLIT
_SUPPLIER_SPLIT_SPEC.loader.exec_module(_SUPPLIER_SPLIT)
split_shipment_workbook_by_supplier = _SUPPLIER_SPLIT.split_shipment_workbook_by_supplier


class PurchaseSupplierSplitTest(unittest.TestCase):
    def test_route_passes_optional_date_fields(self):
        from flask import Flask
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        # This route does not use the inbound services (which load pandas).
        spec = importlib.util.spec_from_file_location(
            "portal_tools.purchase._supplier_route_under_test",
            Path(__file__).resolve().parents[1] / "portal_tools/purchase/routes.py",
        )
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            spec.name: module, "portal_tools.purchase.service": Mock(),
        }):
            spec.loader.exec_module(module)
        run_purchase_supplier_split = module.run_purchase_supplier_split

        app = Flask(__name__)
        result = SimpleNamespace(archive_bytes=b"zip", output_name="out.zip", output_names=["A.xlsx"],
                                 sheet_name="Sheet", supplier_count=1, row_count=2, skipped_row_count=0)
        processor = Mock(return_value=result)
        deps = SimpleNamespace(
            tool_map={"purchase_supplier_split": {"name": "供应商拆分"}},
            set_audit_context=Mock(), save_uploaded_workbook=Mock(return_value=Path("input.xlsx")),
            record_tool_run_event=Mock(), send_archived_bytes=Mock(return_value="download"),
        )
        for data, mode, day in (({}, "all", ""), ({"date_filter": "after", "filter_date": "2026-11-04"}, "after", "2026-11-04")):
            with app.test_request_context(method="POST", data=data), patch.dict(
                sys.modules, {"processors": SimpleNamespace(split_shipment_workbook_by_supplier=processor)}
            ):
                self.assertEqual(run_purchase_supplier_split(deps), "download")
                processor.assert_called_with(Path("input.xlsx"), date_filter=mode, filter_date=day)

    def _split_dates(self, **kwargs):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "出货明细.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(["更新日期", "供应商", "编号"])
            for row in [
                [datetime(2026, 11, 4, 23, 59), "持续供应商", "新订单"],
                ["2026/01/01", "持续供应商", "旧订单"],
                [None, "持续供应商", "无日期订单"],
                ["2026年1月2日", "临时供应商", "结束订单"],
                ["2026-11-05", "未来供应商", "未来订单"],
                [None, "空日期供应商", "空日期"],
                ["无效日期", "错误日期供应商", "错误日期"],
                ["2026-11-04", "N/A", "跳过"],
            ]:
                ws.append(row)
            wb.save(path)
            wb.close()
            return split_shipment_workbook_by_supplier(path, **kwargs)

    def test_optional_filter_keeps_original_behavior(self):
        result = self._split_dates()
        self.assertEqual(result.supplier_count, 5)
        self.assertEqual(result.row_count, 7)
        self.assertEqual(self._split_dates(date_filter="all", filter_date="bad").row_count, 7)

    def test_after_selects_suppliers_and_keeps_their_full_history(self):
        result = self._split_dates(date_filter="after", filter_date="2026-11-04")
        self.assertEqual(result.supplier_count, 2)
        self.assertEqual(result.row_count, 4)
        with zipfile.ZipFile(BytesIO(result.archive_bytes)) as archive:
            name = next(name for name in archive.namelist() if "持续供应商" in name)
            wb = load_workbook(BytesIO(archive.read(name)))
            self.assertEqual([r[2] for r in list(wb.active.values)[1:]], ["新订单", "旧订单", "无日期订单"])
            wb.close()

    def test_before_includes_day_and_exports_full_supplier_table(self):
        result = self._split_dates(date_filter="before", filter_date="2026-01-02")
        self.assertEqual(result.supplier_count, 2)
        self.assertEqual(result.row_count, 4)

    def test_empty_range_does_not_fall_back_to_all(self):
        with self.assertRaisesRegex(ValueError, "没有供应商"):
            self._split_dates(date_filter="after", filter_date="2027-01-01")

    def test_invalid_filter_fails_explicitly(self):
        for kwargs in ({"date_filter": "wrong"}, {"date_filter": "after"},
                       {"date_filter": "before", "filter_date": "2026-02-30"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self._split_dates(**kwargs)

    def test_date_formats_and_excel_epochs(self):
        from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900, to_excel
        for epoch in (CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900):
            expected = datetime(2026, 11, 4).date()
            for value in (expected, datetime(2026, 11, 4, 23, 59), "2026/11/4", "2026.11.04",
                          "2026年11月4日", "2026-11-04 23:59:59", "2026-11-04T23:59:59.123",
                          to_excel(datetime(2026, 11, 4), epoch)):
                with self.subTest(value=value, epoch=epoch):
                    self.assertEqual(_SUPPLIER_SPLIT._update_date(value, epoch), expected)
            for value in (None, "", "2026-02-30", "=TODAY()", True):
                self.assertIsNone(_SUPPLIER_SPLIT._update_date(value, epoch))

    def test_filter_requires_unique_date_header_only_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "test.xlsx"
            for headers in (["供应商", "数量"], ["供应商", "更新日期", "更新日期"]):
                wb = Workbook()
                wb.active.append(headers)
                wb.active.append(["A", 1])
                wb.save(path)
                wb.close()
                self.assertEqual(split_shipment_workbook_by_supplier(path).supplier_count, 1)
                with self.assertRaisesRegex(ValueError, "更新日期"):
                    split_shipment_workbook_by_supplier(path, date_filter="after", filter_date="2026-11-04")

    def test_trims_excel_max_column_noise(self) -> None:
        with self.subTest("XFD tail column does not survive split"):
            import tempfile

            with tempfile.TemporaryDirectory(prefix="purchase-supplier-split-test-") as tmpdir:
                tmp_path = Path(tmpdir)
                source_path = tmp_path / "2026年度阿拉秀箱包出货明细（更新2026-06-25）.xlsx"
                workbook = Workbook()
                worksheet = workbook.active
                worksheet.title = "2026年度"
                worksheet.append(["供应商", "产品编号", "数量"])
                worksheet.append(["梁朝禄", "KC001", 10])
                worksheet.append(["雅森", "KC002", 20])
                worksheet.append(["N/A", "KC003", 30])
                worksheet["XFD2"] = ""
                workbook.save(source_path)
                workbook.close()

                result = split_shipment_workbook_by_supplier(source_path)

                self.assertEqual(result.supplier_count, 2)
                self.assertEqual(result.row_count, 2)
                self.assertEqual(result.skipped_row_count, 1)

                archive_path = tmp_path / result.output_name
                archive_path.write_bytes(result.archive_bytes)
                with zipfile.ZipFile(archive_path) as archive:
                    for member_name in archive.namelist():
                        extracted = tmp_path / member_name
                        extracted.write_bytes(archive.read(member_name))
                        output_workbook = load_workbook(extracted)
                        try:
                            output_sheet = output_workbook.active
                            self.assertEqual(output_sheet.max_column, 3)
                            self.assertEqual(output_sheet.max_row, 2)
                        finally:
                            output_workbook.close()

    def test_removes_summary_row_and_disables_table_totals(self) -> None:
        import io
        import tempfile

        with tempfile.TemporaryDirectory(prefix="purchase-supplier-summary-test-") as tmpdir:
            tmp_path = Path(tmpdir)
            source_path = tmp_path / "2026年度阿拉秀箱包出货明细（更新2026-08-11）.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = "2026年度"
            worksheet.append(["更新日期", "数量", "供应商"])
            worksheet.append(["2026-08-10", 10, "梁朝禄"])
            worksheet.append(["2026-08-11", 20, "梁朝禄"])
            worksheet.append(["汇总", "=SUBTOTAL(109,B2:B3)", None])

            table = Table(displayName="ShipmentTable", ref="A1:C4", totalsRowCount=1)
            table.tableColumns = [
                TableColumn(id=1, name="更新日期", totalsRowLabel="汇总"),
                TableColumn(id=2, name="数量", totalsRowFunction="sum"),
                TableColumn(id=3, name="供应商"),
            ]
            table.tableStyleInfo = TableStyleInfo(
                name="TableStyleMedium2",
                showFirstColumn=False,
                showLastColumn=False,
                showRowStripes=True,
                showColumnStripes=False,
            )
            worksheet.add_table(table)
            workbook.save(source_path)
            workbook.close()

            result = split_shipment_workbook_by_supplier(source_path)

            self.assertEqual(result.supplier_count, 1)
            self.assertEqual(result.row_count, 2)
            self.assertEqual(result.skipped_row_count, 0)

            with zipfile.ZipFile(io.BytesIO(result.archive_bytes)) as archive:
                output_workbook = load_workbook(io.BytesIO(archive.read(result.output_names[0])))
                try:
                    output_sheet = output_workbook.active
                    self.assertEqual(output_sheet.max_row, 3)
                    self.assertEqual(output_sheet.cell(3, 1).value, "2026-08-11")
                    self.assertEqual(output_sheet.cell(3, 3).value, "梁朝禄")

                    output_table = next(iter(output_sheet.tables.values()))
                    self.assertEqual(output_table.ref, "A1:C3")
                    self.assertEqual(output_table.totalsRowCount, 0)
                    self.assertFalse(output_table.totalsRowShown)
                    for column in output_table.tableColumns:
                        self.assertIsNone(column.totalsRowLabel)
                        self.assertIsNone(column.totalsRowFunction)
                        self.assertIsNone(column.totalsRowFormula)
                finally:
                    output_workbook.close()
