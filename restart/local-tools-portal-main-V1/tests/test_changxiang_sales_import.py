from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from portal_tools.changxiang_sales_import.store import (
    append_missing_mapping_rows,
    apply_mapping_update,
    customer_mapping_spec,
    load_mapping_rows,
    mapping_stats,
    preview_mapping_update,
    save_mapping_rows,
    target_mapping_spec,
)
from processors.changxiang_sales_import import (
    MissingCustomerMappingsError,
    SOURCE_FORMAT_TARGET_LYNX,
    SOURCE_FORMAT_VENDOR_PURCHASE_ORDERS,
    SOURCE_TARGET_HEADER,
    build_final_workbook,
    build_stage_one_workbook,
    read_customer_mapping_upload,
    read_target_mapping_upload,
)
from tests.changxiang_sales_import_fixtures import (
    synthetic_key,
    synthetic_vpc,
    target_gate_fixture,
    vendor_gate_fixture,
)


ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = ROOT / "tool_library" / "data" / "changxiang_sales_import"
REAL_FLOW_DIR = Path("/Users/jackchen/Desktop/畅想导入流程")
REAL_SOURCE = REAL_FLOW_DIR / "Vendor Purchase Orders - Quantity by Shipment_20260813-201014992.xlsx"
REAL_TARGET_SOURCE = REAL_FLOW_DIR / "TG 新订单 0824.xlsx"


def _source_workbook(path: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["Vendor Purchase Orders - Quantity by Shipment"])
    worksheet.append(["11.5.0"])
    headers = [
        "",
        "PO No.",
        "Customer Name",
        "Product Category",
        "PO Date",
        "FF Due Date",
        "Final Destination",
        "Keycode/ Style No.",
        "Total Qty",
    ]
    worksheet.append(headers)
    worksheet.append(["", "PO-1", "KMART", "040 - DINING", date(2026, 8, 13), date(2026, 10, 13), "AU", "111", 10])
    worksheet.append(["", "PO-1", "KMART", "040 - DINING", date(2026, 8, 13), date(2026, 10, 13), "AU", "222", 5])
    worksheet.append(["", "PO-2", "KMART", "076 - OTHER", date(2026, 8, 14), date(2026, 10, 20), "NZ", "333", 7])
    workbook.save(path)


def _customer_rows() -> list[dict[str, str]]:
    return [
        {"客户名称": "KMART 040", "客户编码": "CST001"},
        {"客户名称": "KMART 076", "客户编码": "CST045"},
    ]


def _target_customer_rows() -> list[dict[str, str]]:
    return [
        {"客户名称": "TARGET 040", "客户编码": "CST036"},
        {"客户名称": "TARGET 040（KH）", "客户编码": "CST041"},
    ]


def _target_source_workbook(path: Path) -> None:
    workbook = Workbook()
    workbook.properties.created = datetime(2026, 8, 24, 2, 3, 31)
    worksheet = workbook.active
    headers = [
        "PO_NO",
        "PO_STATUS",
        "DC_PROC_TYPE",
        "EVENT_DESC",
        "FOB_COST",
        "FF_DATE",
        "PORT_OF_LDNG",
        "PRD_DESC",
        "VPC_CASE_PACK_ID",
        "KMART_KEYCODE",
        "ORDER_QTY",
        "DEPT_NO",
        "DEPT_NAME",
    ]
    worksheet.append(headers)
    worksheet.append([1001, "On Order", "CONVEYABLE", "", 1.2, "13/10/2026", "Ningbo", "ONE", "SRC-111", 111, 10, "040", "DINING"])
    worksheet.append([1001, "On Order", "CONVEYABLE", "", 1.2, "13/10/2026", "Ningbo", "ONE", "SRC-111", 111, 2, "040", "DINING"])
    worksheet.append([None] * len(headers))
    worksheet.append(headers)
    worksheet.append([1002, "On Order", "CONVEYABLE", "", 1.3, "03/11/2026", "Sihanoukville", "TWO", "", 222, 5, "040", "DINING"])
    worksheet.append([1003, "On Order", "CONVEYABLE", "", 1.4, "04/11/2026", "Ningbo", "THREE", "", 333, 7, "040", "DINING"])
    worksheet.append([1004, "Cancelled", "CONVEYABLE", "", 1.5, "04/11/2026", "Ningbo", "CANCELLED", "SRC-999", 999, 100, "040", "DINING"])
    workbook.save(path)


def _save_stage_bytes(path: Path, payload: bytes, *, duplicate_contract: bool = False) -> None:
    path.write_bytes(payload)
    workbook = load_workbook(path)
    sales = workbook["销售合同"]
    sales.cell(row=2, column=1, value="S-001")
    sales.cell(row=3, column=1, value="S-001" if duplicate_contract else "S-002")
    workbook.save(path)


class ChangxiangSalesImportProcessorTests(unittest.TestCase):
    def test_stage_one_fails_closed_when_customer_mapping_is_missing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-stage1-") as temporary_dir:
            source_path = Path(temporary_dir) / "source.xlsx"
            _source_workbook(source_path)
            with self.assertRaises(MissingCustomerMappingsError) as context:
                build_stage_one_workbook(source_path, _customer_rows()[:1])
            self.assertEqual(context.exception.customer_keys, ("KMART 076",))

    def test_two_stage_workflow_keeps_single_number_when_target_is_missing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-stage2-") as temporary_dir:
            root = Path(temporary_dir)
            source_path = root / "source.xlsx"
            stage_path = root / "stage.xlsx"
            _source_workbook(source_path)
            stage = build_stage_one_workbook(source_path, _customer_rows())
            self.assertEqual(stage.source_format, SOURCE_FORMAT_VENDOR_PURCHASE_ORDERS)
            self.assertEqual(stage.sales_contract_count, 2)
            self.assertEqual(stage.product_row_count, 3)
            self.assertEqual(stage.total_quantity, 22)
            stage_workbook = load_workbook(BytesIO(stage.workbook_bytes), data_only=False)
            self.assertEqual(stage_workbook["销售合同"].cell(row=3, column=4).value, "CST045")
            self.assertEqual(stage_workbook["销售合同"].cell(row=3, column=5).value, "KMART 076")
            self.assertIsNone(stage_workbook["销售合同"].cell(row=3, column=6).value)
            stage_workbook.close()
            _save_stage_bytes(stage_path, stage.workbook_bytes)

            final = build_final_workbook(
                stage_path,
                [
                    {"KMART_KEYCODE": "111", "TARGET_KEYCODE": "T-111"},
                    {"KMART_KEYCODE": "333", "TARGET_KEYCODE": "T-333"},
                ],
            )
            self.assertEqual(final.unmatched_target_keys, ("222",))
            self.assertEqual(final.unmatched_target_row_count, 1)
            final_path = root / "final.xlsx"
            final_path.write_bytes(final.workbook_bytes)
            workbook = load_workbook(final_path, data_only=False)
            sales = workbook["销售合同"]
            products = workbook["产品资料"]
            self.assertEqual(sales.cell(row=2, column=1).value, "S-001")
            self.assertEqual(sales.cell(row=2, column=2).value, "S-001")
            self.assertEqual(sales.cell(row=2, column=13).value, "2026-08-13")
            self.assertEqual(sales.cell(row=2, column=14).value, "2026-10-06")
            self.assertEqual(products.max_column, 3)
            self.assertEqual(products.cell(row=2, column=1).value, "S-001")
            self.assertEqual(products.cell(row=2, column=2).value, "111（T-111）")
            self.assertEqual(products.cell(row=3, column=2).value, "222")
            self.assertEqual(products.cell(row=4, column=2).value, "333（T-333）")
            self.assertFalse(any(
                isinstance(cell.value, str) and cell.value.startswith("=")
                for worksheet in workbook.worksheets
                for row in worksheet.iter_rows()
                for cell in row
            ))

    def test_target_lynx_format_is_normalized_and_source_vpc_takes_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-target-source-") as temporary_dir:
            root = Path(temporary_dir)
            source_path = root / "TG 新订单 0824.xlsx"
            stage_path = root / "stage.xlsx"
            _target_source_workbook(source_path)

            stage = build_stage_one_workbook(source_path, _target_customer_rows())

            self.assertEqual(stage.source_format, SOURCE_FORMAT_TARGET_LYNX)
            self.assertEqual(stage.sales_contract_count, 3)
            self.assertEqual(stage.product_row_count, 3)
            self.assertEqual(stage.total_quantity, 24)
            self.assertEqual(
                {(row.kmart_keycode, row.target_keycode) for row in stage.source_target_rows},
                {("111", "SRC-111")},
            )
            stage_path.write_bytes(stage.workbook_bytes)
            workbook = load_workbook(stage_path, data_only=False)
            sales = workbook["销售合同"]
            products = workbook["产品资料"]
            self.assertEqual(sales.cell(row=2, column=4).value, "CST036")
            self.assertEqual(sales.cell(row=2, column=5).value, "TARGET 040")
            self.assertEqual(sales.cell(row=2, column=13).value.date(), date(2026, 8, 24))
            self.assertEqual(sales.cell(row=2, column=14).value.date(), date(2026, 10, 6))
            self.assertEqual(sales.cell(row=3, column=4).value, "CST041")
            self.assertEqual(sales.cell(row=3, column=5).value, "TARGET 040（KH）")
            self.assertEqual(products.cell(row=1, column=5).value, SOURCE_TARGET_HEADER)
            self.assertTrue(products.column_dimensions["E"].hidden)
            self.assertEqual(products.cell(row=2, column=3).value, 12)
            self.assertEqual(products.cell(row=2, column=5).value, "SRC-111")
            for row_number in range(2, sales.max_row + 1):
                sales.cell(row=row_number, column=1, value=f"TG-{row_number - 1:03d}")
            workbook.save(stage_path)
            workbook.close()

            final = build_final_workbook(
                stage_path,
                [
                    {"KMART_KEYCODE": "111", "TARGET_KEYCODE": "STALE-111"},
                    {"KMART_KEYCODE": "222", "TARGET_KEYCODE": "MAP-222"},
                ],
            )

            self.assertEqual(final.unmatched_target_keys, ("333",))
            self.assertEqual(final.unmatched_target_row_count, 1)
            final_path = root / "final.xlsx"
            final_path.write_bytes(final.workbook_bytes)
            final_workbook = load_workbook(final_path, data_only=False)
            final_products = final_workbook["产品资料"]
            self.assertEqual(final_products.max_column, 3)
            self.assertEqual(final_products.cell(row=2, column=2).value, "111（SRC-111）")
            self.assertEqual(final_products.cell(row=3, column=2).value, "222（MAP-222）")
            self.assertEqual(final_products.cell(row=4, column=2).value, "333")
            final_workbook.close()

    def test_stage_two_accepts_legacy_stage_file_without_source_target_helper(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-legacy-stage-") as temporary_dir:
            root = Path(temporary_dir)
            source_path = root / "source.xlsx"
            stage_path = root / "legacy-stage.xlsx"
            _source_workbook(source_path)
            stage = build_stage_one_workbook(source_path, _customer_rows())
            stage_path.write_bytes(stage.workbook_bytes)
            workbook = load_workbook(stage_path)
            workbook["产品资料"].delete_cols(5)
            for row_number in range(2, workbook["销售合同"].max_row + 1):
                workbook["销售合同"].cell(row=row_number, column=1, value=f"S-{row_number - 1:03d}")
            workbook.save(stage_path)
            workbook.close()

            final = build_final_workbook(stage_path, [])

            self.assertEqual(final.product_row_count, 3)
            self.assertEqual(final.unmatched_target_keys, ("111", "222", "333"))

    def test_stage_two_rejects_one_sales_contract_for_multiple_customer_contracts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-contract-conflict-") as temporary_dir:
            root = Path(temporary_dir)
            source_path = root / "source.xlsx"
            stage_path = root / "stage.xlsx"
            _source_workbook(source_path)
            stage = build_stage_one_workbook(source_path, _customer_rows())
            _save_stage_bytes(stage_path, stage.workbook_bytes, duplicate_contract=True)
            with self.assertRaisesRegex(ValueError, "同时用于客户合同"):
                build_final_workbook(stage_path, [])

    def test_mapping_upload_detects_conflicting_duplicate_keys(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-map-upload-") as temporary_dir:
            path = Path(temporary_dir) / "target.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["KMART_KEYCODE", "TARGET_KEYCODE"])
            worksheet.append([111, "T-111"])
            worksheet.append([111, "T-999"])
            workbook.save(path)
            parsed = read_target_mapping_upload(path)
            self.assertEqual(parsed.imported_count, 1)
            self.assertEqual(parsed.duplicate_count, 1)
            self.assertEqual(len(parsed.conflicts), 1)

    def test_customer_export_upload_uses_name_and_code_and_ignores_extra_columns(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-customer-upload-") as temporary_dir:
            path = Path(temporary_dir) / "customers.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["客户编码", "客户名称", "客户分类", "业务员", "禁用状态"])
            worksheet.append(["CST001", "KMART 040", "重点客户", "张颖春", "否"])
            worksheet.append(["CST045", "KMART 076", "重点客户", "张颖春", "否"])
            workbook.save(path)

            parsed = read_customer_mapping_upload(path)

            self.assertEqual(parsed.imported_count, 2)
            self.assertEqual(parsed.rows[1], {"客户名称": "KMART 076", "客户编码": "CST045"})
            self.assertFalse(parsed.conflicts)
            self.assertFalse(parsed.invalid_rows)


class ChangxiangSalesImportStoreTests(unittest.TestCase):
    def test_concurrent_target_auto_append_keeps_both_new_mappings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-target-auto-append-") as temporary_dir:
            state_dir = Path(temporary_dir)
            spec = target_mapping_spec(state_dir, SEED_DIR)
            initial_count = len(load_mapping_rows(spec))

            def append(kmart: str, target: str):
                return append_missing_mapping_rows(
                    spec,
                    [{"KMART_KEYCODE": kmart, "TARGET_KEYCODE": target}],
                )

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(
                    executor.map(
                        lambda values: append(*values),
                        (("AUTO-CONCURRENT-1", "AUTO-TARGET-1"), ("AUTO-CONCURRENT-2", "AUTO-TARGET-2")),
                    )
                )

            rows = {row["KMART_KEYCODE"]: row for row in load_mapping_rows(spec)}
            self.assertEqual(rows["AUTO-CONCURRENT-1"]["TARGET_KEYCODE"], "AUTO-TARGET-1")
            self.assertEqual(rows["AUTO-CONCURRENT-2"]["TARGET_KEYCODE"], "AUTO-TARGET-2")
            self.assertEqual(len(rows), initial_count + 2)
            self.assertEqual(sorted(result.added_count for result in results), [1, 1])

    def test_existing_legacy_customer_workbook_remains_readable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-legacy-customer-map-") as temporary_dir:
            state_dir = Path(temporary_dir)
            spec = customer_mapping_spec(state_dir, SEED_DIR)
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["客户匹配键", "客户编号", "联系人"])
            worksheet.append(["KMART 040", "CST001", "Bobo Leung"])
            workbook.save(spec.path)

            self.assertEqual(
                load_mapping_rows(spec),
                [{"客户名称": "KMART 040", "客户编码": "CST001"}],
            )

    def test_seed_counts_and_upsert_preserve_absent_rows_with_backup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-map-store-") as temporary_dir:
            state_dir = Path(temporary_dir)
            customer_spec = customer_mapping_spec(state_dir, SEED_DIR)
            target_spec = target_mapping_spec(state_dir, SEED_DIR)
            self.assertEqual(mapping_stats(customer_spec)["total"], 50)
            self.assertEqual(mapping_stats(target_spec)["total"], 543)

            current_rows = load_mapping_rows(customer_spec)
            preview = preview_mapping_update(
                customer_spec,
                current_rows,
                [{"客户名称": "KMART 040", "客户编码": "CST999"}],
            )
            self.assertTrue(preview.requires_confirmation)
            self.assertEqual(preview.changed_count, 1)

            result = apply_mapping_update(
                customer_spec,
                [
                    {"客户名称": "KMART 040", "客户编码": "CST999"},
                    {"客户名称": "New Customer", "客户编码": "CST076"},
                ],
            )
            self.assertEqual(result.total_count, 51)
            self.assertIsNotNone(result.backup_path)
            assert result.backup_path is not None
            self.assertTrue(result.backup_path.exists())
            rows = {row["客户名称"]: row for row in load_mapping_rows(customer_spec)}
            self.assertIn("KMART 015", rows)
            self.assertEqual(rows["KMART 040"]["客户编码"], "CST999")
            self.assertEqual(rows["New Customer"]["客户编码"], "CST076")


class ChangxiangSalesImportPortableGateTests(unittest.TestCase):
    def test_private_acceptance_is_opt_in_and_missing_inputs_fail(self) -> None:
        loader = unittest.TestLoader()
        suite = load_tests(loader, unittest.TestSuite(), None)
        discovered = {test.id() for group in suite for test in group}
        self.assertFalse(any("PrivateSampleTests" in name for name in discovered))
        self.assertIn(f"{__name__}.{type(self).__name__}.test_synthetic_vendor_reproduces_observed_gate_counts", discovered)
        self.assertIn(f"{__name__}.{type(self).__name__}.test_synthetic_target_reproduces_observed_counts_and_vpc_values", discovered)
        private_suite = loader.loadTestsFromTestCase(ChangxiangSalesImportPrivateSampleTests)
        with tempfile.TemporaryDirectory(prefix="changxiang-missing-private-") as temporary_dir:
            missing = Path(temporary_dir) / "not-provided.xlsx"
            with patch(f"{__name__}.REAL_SOURCE", missing), patch(f"{__name__}.REAL_TARGET_SOURCE", missing):
                result = unittest.TestResult()
                private_suite.run(result)
        self.assertEqual(result.testsRun, 2)
        self.assertEqual(len(result.failures), 2)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.skipped, [])

    def test_synthetic_vendor_reproduces_observed_gate_counts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-portable-vendor-") as temporary_dir:
            root = Path(temporary_dir)
            source = root / "synthetic-vendor.xlsx"
            customers, targets = vendor_gate_fixture(source)
            stage = build_stage_one_workbook(source, customers)
            self.assertEqual(stage.source_format, SOURCE_FORMAT_VENDOR_PURCHASE_ORDERS)
            self.assertEqual(stage.sales_contract_count, 37)
            self.assertEqual(stage.product_row_count, 92)
            self.assertEqual(stage.total_quantity, 121616)
            stage_path = root / "stage.xlsx"
            stage_path.write_bytes(stage.workbook_bytes)
            workbook = load_workbook(stage_path)
            for row_number in range(2, workbook["销售合同"].max_row + 1):
                workbook["销售合同"].cell(row=row_number, column=1, value=f"SYN-{row_number:04d}")
            workbook.save(stage_path)
            workbook.close()
            final = build_final_workbook(stage_path, targets)
            self.assertEqual(set(final.unmatched_target_keys), {f"SYN-MISSING-{n:02d}" for n in range(27)})
            self.assertEqual(final.unmatched_target_row_count, 54)

    def test_synthetic_target_reproduces_observed_counts_and_vpc_values(self) -> None:
        with tempfile.TemporaryDirectory(prefix="changxiang-portable-target-") as temporary_dir:
            root = Path(temporary_dir)
            source = root / "synthetic-target.xlsx"
            customers, targets = target_gate_fixture(source)
            target_spec = target_mapping_spec(root, root / "unused-synthetic-seed")
            save_mapping_rows(target_spec, targets)
            self.assertEqual(len(load_mapping_rows(target_spec)), 543)
            stage = build_stage_one_workbook(source, customers)
            self.assertEqual(stage.source_format, SOURCE_FORMAT_TARGET_LYNX)
            self.assertEqual(stage.sales_contract_count, 18)
            self.assertEqual(stage.product_row_count, 89)
            self.assertEqual(stage.total_quantity, 62826)
            self.assertEqual(len(stage.source_target_rows), 81)
            auto_append = append_missing_mapping_rows(target_spec, (
                {"KMART_KEYCODE": row.kmart_keycode, "TARGET_KEYCODE": row.target_keycode}
                for row in stage.source_target_rows
            ))
            self.assertEqual(auto_append.incoming_count, 81)
            self.assertEqual(auto_append.added_count, 26)
            self.assertEqual(auto_append.unchanged_count, 54)
            self.assertEqual(auto_append.conflicts, (
                f"{synthetic_key(54)} 当前为 {synthetic_vpc(54, 8)}，源文件为 {synthetic_vpc(54)}",
            ))
            self.assertEqual(auto_append.total_count, 569)
            stored = {row["KMART_KEYCODE"]: row["TARGET_KEYCODE"] for row in load_mapping_rows(target_spec)}
            self.assertEqual(stored[synthetic_key(54)], synthetic_vpc(54, 8))
            stage_path = root / "stage.xlsx"
            stage_path.write_bytes(stage.workbook_bytes)
            workbook = load_workbook(stage_path)
            sales = workbook["销售合同"]
            self.assertEqual(sum(sales.cell(row=n, column=5).value == "TARGET 040（KH）"
                                 for n in range(2, sales.max_row + 1)), 5)
            for row_number in range(2, sales.max_row + 1):
                sales.cell(row=row_number, column=1, value=f"SYN-TG-{row_number:04d}")
            workbook.save(stage_path)
            workbook.close()
            final = build_final_workbook(stage_path, load_mapping_rows(target_spec))
            self.assertFalse(final.unmatched_target_keys)
            self.assertEqual(final.unmatched_target_row_count, 0)
            workbook = load_workbook(BytesIO(final.workbook_bytes))
            products = workbook["产品资料"]
            numbers = {products.cell(row=n, column=2).value for n in range(2, products.max_row + 1)}
            # Source wins the conflict; a new source VPC and mapping-only fallback survive.
            for number in (54, 600, 55):
                self.assertIn(f"{synthetic_key(number)}（{synthetic_vpc(number)}）", numbers)
            self.assertNotIn(f"{synthetic_key(54)}（{synthetic_vpc(54, 8)}）", numbers)
            workbook.close()


class ChangxiangSalesImportPrivateSampleTests(unittest.TestCase):
    """Explicit local acceptance only; default discovery uses portable fixtures."""

    def test_real_sample_reproduces_observed_gate_counts(self) -> None:
        self.assertTrue(REAL_SOURCE.is_file(), "需要本机私有真实工作流样本；请运行默认合成验收或提供原样本")
        with tempfile.TemporaryDirectory(prefix="changxiang-real-sample-") as temporary_dir:
            state_dir = Path(temporary_dir)
            customer_spec = customer_mapping_spec(state_dir, SEED_DIR)
            target_spec = target_mapping_spec(state_dir, SEED_DIR)
            stage = build_stage_one_workbook(REAL_SOURCE, load_mapping_rows(customer_spec))
            self.assertEqual(stage.sales_contract_count, 37)
            self.assertEqual(stage.product_row_count, 92)
            self.assertEqual(stage.total_quantity, 121616)
            stage_path = state_dir / "stage.xlsx"
            stage_path.write_bytes(stage.workbook_bytes)
            workbook = load_workbook(stage_path)
            for row_number in range(2, workbook["销售合同"].max_row + 1):
                workbook["销售合同"].cell(row=row_number, column=1, value=f"S-{row_number - 1:04d}")
            workbook.save(stage_path)
            workbook.close()

            final = build_final_workbook(stage_path, load_mapping_rows(target_spec))
            self.assertEqual(len(final.unmatched_target_keys), 27)
            self.assertEqual(final.unmatched_target_row_count, 54)

    def test_real_target_sample_reproduces_observed_counts_and_vpc_values(self) -> None:
        self.assertTrue(REAL_TARGET_SOURCE.is_file(), "需要本机私有 Target 新订单样本；请运行默认合成验收或提供原样本")
        with tempfile.TemporaryDirectory(prefix="changxiang-real-target-") as temporary_dir:
            state_dir = Path(temporary_dir)
            customer_spec = customer_mapping_spec(state_dir, SEED_DIR)
            target_spec = target_mapping_spec(state_dir, SEED_DIR)
            stage = build_stage_one_workbook(REAL_TARGET_SOURCE, load_mapping_rows(customer_spec))
            self.assertEqual(stage.source_format, SOURCE_FORMAT_TARGET_LYNX)
            self.assertEqual(stage.sales_contract_count, 18)
            self.assertEqual(stage.product_row_count, 89)
            self.assertEqual(stage.total_quantity, 62826)
            self.assertEqual(len(stage.source_target_rows), 81)
            auto_append = append_missing_mapping_rows(
                target_spec,
                (
                    {
                        "KMART_KEYCODE": row.kmart_keycode,
                        "TARGET_KEYCODE": row.target_keycode,
                    }
                    for row in stage.source_target_rows
                ),
            )
            self.assertEqual(auto_append.incoming_count, 81)
            self.assertEqual(auto_append.added_count, 26)
            self.assertEqual(auto_append.unchanged_count, 54)
            self.assertEqual(
                auto_append.conflicts,
                ("43818242 当前为 73299394*8A，源文件为 73299394*12A",),
            )
            self.assertEqual(auto_append.total_count, 569)
            stage_path = state_dir / "target-stage.xlsx"
            stage_path.write_bytes(stage.workbook_bytes)
            workbook = load_workbook(stage_path)
            self.assertEqual(
                sum(
                    1
                    for row_number in range(2, workbook["销售合同"].max_row + 1)
                    if workbook["销售合同"].cell(row=row_number, column=5).value == "TARGET 040（KH）"
                ),
                5,
            )
            for row_number in range(2, workbook["销售合同"].max_row + 1):
                workbook["销售合同"].cell(row=row_number, column=1, value=f"TG-{row_number - 1:04d}")
            workbook.save(stage_path)
            workbook.close()

            final = build_final_workbook(stage_path, load_mapping_rows(target_spec))
            self.assertFalse(final.unmatched_target_keys)
            final_path = state_dir / "target-final.xlsx"
            final_path.write_bytes(final.workbook_bytes)
            final_workbook = load_workbook(final_path, data_only=False)
            product_numbers = {
                clean
                for row_number in range(2, final_workbook["产品资料"].max_row + 1)
                if (clean := str(final_workbook["产品资料"].cell(row=row_number, column=2).value or ""))
            }
            self.assertIn("43818242（73299394*12A）", product_numbers)
            self.assertIn("43806676（73253952*12A）", product_numbers)
            final_workbook.close()


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    """Release discovery never depends on a developer's private Desktop files.

    Run ChangxiangSalesImportPrivateSampleTests explicitly for real-sample acceptance.
    Missing private inputs then fail, rather than becoming a skipped release gate.
    """
    return unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in (
        ChangxiangSalesImportProcessorTests,
        ChangxiangSalesImportStoreTests,
        ChangxiangSalesImportPortableGateTests,
    ))


if __name__ == "__main__":
    unittest.main()
