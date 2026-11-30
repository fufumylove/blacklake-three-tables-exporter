from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from portal_tools.label_splitter.service import read_label_product_map_rows
from portal_tools.product_library.importer import (
    ProductLibraryImportDeps,
    import_product_library_from_workbook,
)


TAIL_ROW = 10000
TAIL_FILL = PatternFill(fill_type="solid", fgColor="FFFFFFFF")
BASE_DIR = Path(__file__).resolve().parents[1]


def _load_processor_module(filename: str):
    module_name = f"tail_guard_{Path(filename).stem}"
    module_path = BASE_DIR / "processors" / filename
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载测试模块：{module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


inspection_application_merge = _load_processor_module("inspection_application_merge.py")
inspection_spot_report = _load_processor_module("inspection_spot_report.py")
packaging_reference = _load_processor_module("packaging_reference.py")
purchase_dispatch = _load_processor_module("purchase_dispatch.py")
purchase_remark_names = _load_processor_module("purchase_remark_names.py")
purchase_supplier_addresses = _load_processor_module("purchase_supplier_addresses.py")
purchase_supplier_split = _load_processor_module("purchase_supplier_split.py")

build_inspection_application_merge_workbook_bytes = (
    inspection_application_merge.build_inspection_application_merge_workbook_bytes
)
AUDITOR_REGISTRY_HEADERS = inspection_spot_report.AUDITOR_REGISTRY_HEADERS
load_auditor_registry_rows = inspection_spot_report.load_auditor_registry_rows
parse_packaging_reference_workbook = packaging_reference.parse_packaging_reference_workbook
REQUIRED_HEADERS = purchase_dispatch.REQUIRED_HEADERS
load_inbound_rows = purchase_dispatch.load_inbound_rows
add_chinese_names_to_purchase_remarks = purchase_remark_names.add_chinese_names_to_purchase_remarks
SupplierAddressBookRow = purchase_supplier_addresses.SupplierAddressBookRow
extract_supplier_address_rows = purchase_supplier_addresses.extract_supplier_address_rows
fill_production_task_supplier_addresses = purchase_supplier_addresses.fill_production_task_supplier_addresses
split_shipment_workbook_by_supplier = purchase_supplier_split.split_shipment_workbook_by_supplier


def _write_tail_workbook(path: Path, rows: list[list[object]], *, sheet_name: str = "Sheet1") -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet_name
    for row in rows:
        worksheet.append(row)
    worksheet.cell(row=TAIL_ROW, column=1).fill = TAIL_FILL
    workbook.save(path)
    workbook.close()


class ExcelTailGuardTest(unittest.TestCase):
    def test_label_product_map_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="label-tail-guard-") as tmpdir:
            path = Path(tmpdir) / "产品资料.xlsx"
            _write_tail_workbook(
                path,
                [
                    ["产品编号", "中文品名", "产品条码", "客户产品编号"],
                    ["KC-001", "基线产品", "1234567890", "CPID-001"],
                ],
            )

            rows = read_label_product_map_rows(path)

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["产品编号"], "KC-001")

    def test_product_library_import_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-tail-guard-") as tmpdir:
            root = Path(tmpdir)
            path = root / "产品资料库导入.xlsx"
            _write_tail_workbook(
                path,
                [
                    ["keycode", "产品条码", "中文品名", "英文品名", "材质", "售价"],
                    ["PL-001", "1234567890123", "导入产品", "Imported Product", "PP", "2.34"],
                ],
            )

            saved: list[dict[str, object]] = []
            def upsert_product(_db_path, **kwargs):
                saved.append(kwargs)
                return {"id": len(saved)}, True

            deps = ProductLibraryImportDeps(
                ensure_db=lambda: root / "products.sqlite3",
                upsert_product=upsert_product,
                current_user_id=lambda: 1,
                store_asset_file=lambda **_kwargs: {},
            )
            summary, _log_text = import_product_library_from_workbook(path, None, root, deps)

            self.assertEqual(summary["rows"], 1)
            self.assertEqual(summary["created"], 1)
            self.assertEqual(saved[0]["keycode"], "PL-001")
            self.assertEqual(saved[0]["barcode"], "1234567890123")

    def test_inspection_application_merge_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="inspection-merge-tail-guard-") as tmpdir:
            path = Path(tmpdir) / "2026年6月10日柬埔寨验货申请.xlsx"
            _write_tail_workbook(
                path,
                [
                    ["验货号码", "合同编号", "产品编号", "中文品名", "数量"],
                    ["QCB-001", "C-001", "KC-001", "水杯", 10],
                ],
            )

            result = build_inspection_application_merge_workbook_bytes([path])

            self.assertEqual(result.merged_row_count, 1)
            self.assertEqual(result.source_count, 1)

    def test_packaging_reference_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-tail-guard-") as tmpdir:
            path = Path(tmpdir) / "包装基准表.xlsx"
            _write_tail_workbook(
                path,
                [
                    ["Kmart Keycode", "Target Keycode", "Product Description", "Country", "APN"],
                    ["100001", "200001", "Storage Box", "China", "930000000001"],
                ],
            )

            payload = parse_packaging_reference_workbook(path)

            self.assertEqual(payload["row_count"], 1)
            self.assertEqual(payload["rows"][0]["product_description"], "Storage Box")

    def test_inspection_spot_auditor_registry_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="auditor-registry-tail-guard-") as tmpdir:
            path = Path(tmpdir) / "验货员编号维护表.xlsx"
            _write_tail_workbook(
                path,
                [
                    list(AUDITOR_REGISTRY_HEADERS),
                    ["张三", "Zhang San", "Zhang San", "CERT-001", "Y"],
                ],
            )

            rows = load_auditor_registry_rows(path)

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["证书编号"], "CERT-001")

    def test_purchase_remark_names_ignore_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="purchase-remark-tail-guard-") as tmpdir:
            path = Path(tmpdir) / "采购计划.xlsx"
            _write_tail_workbook(
                path,
                [
                    ["产品编号", "中文品名", "合同备注"],
                    ["KC12345", "杯子", "请确认 KEYCODE: KC12345"],
                ],
            )

            result = add_chinese_names_to_purchase_remarks(None, path)

            self.assertEqual(result.matched_cells, 1)
            output_workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=True)
            try:
                self.assertIn("杯子", str(output_workbook.active["C2"].value))
            finally:
                output_workbook.close()

    def test_purchase_supplier_address_tools_ignore_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="purchase-address-tail-guard-") as tmpdir:
            root = Path(tmpdir)
            address_path = root / "供应商列表.xlsx"
            _write_tail_workbook(
                address_path,
                [
                    ["公司名称", "详细地址"],
                    ["浙江奇龙塑胶有限公司", "浙江省台州市路桥区"],
                ],
            )

            imported = extract_supplier_address_rows(address_path)
            self.assertEqual(imported.imported_count, 1)

            task_path = root / "生产任务单.xlsx"
            _write_tail_workbook(
                task_path,
                [
                    ["标题"],
                    ["序号", "物料编码", "供应商", "供应商地址"],
                    [1, "A001", "浙江奇龙塑胶有限公司", ""],
                ],
                sheet_name="Sheet0",
            )

            result = fill_production_task_supplier_addresses(
                task_path,
                [SupplierAddressBookRow("浙江奇龙塑胶有限公司", "浙江省台州市路桥区")],
            )

            self.assertEqual(result.updated_count, 1)
            self.assertEqual(result.supplier_row_count, 1)

    def test_purchase_supplier_split_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="supplier-split-tail-guard-") as tmpdir:
            root = Path(tmpdir)
            path = root / "出货明细.xlsx"
            _write_tail_workbook(
                path,
                [
                    ["供应商", "产品编号", "数量"],
                    ["梁朝禄", "KC001", 10],
                    ["雅森", "KC002", 20],
                    ["N/A", "KC003", 30],
                ],
            )

            result = split_shipment_workbook_by_supplier(path)

            self.assertEqual(result.supplier_count, 2)
            self.assertEqual(result.row_count, 2)
            self.assertEqual(result.skipped_row_count, 1)
            with zipfile.ZipFile(io.BytesIO(result.archive_bytes), "r") as archive:
                for member_name in archive.namelist():
                    output_workbook = load_workbook(io.BytesIO(archive.read(member_name)))
                    try:
                        self.assertEqual(output_workbook.active.max_row, 2)
                    finally:
                        output_workbook.close()

    def test_purchase_dispatch_ignores_empty_tail_rows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="purchase-dispatch-tail-guard-") as tmpdir:
            path = Path(tmpdir) / "进仓数据.xlsx"
            data_row = {header: f"{header}-值" for header in REQUIRED_HEADERS}
            data_row["TLP#"] = "TLP-001"
            _write_tail_workbook(
                path,
                [
                    list(REQUIRED_HEADERS),
                    [data_row[header] for header in REQUIRED_HEADERS],
                ],
            )

            rows = load_inbound_rows(path)

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["TLP#"], "TLP-001")


if __name__ == "__main__":
    unittest.main()
