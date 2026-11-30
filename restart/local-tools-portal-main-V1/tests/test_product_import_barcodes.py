from __future__ import annotations

import io
import json
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from unittest import mock

from flask import Flask, Response
from openpyxl import load_workbook

from portal_tools.product_import_conversion import store
from portal_tools.product_import_conversion.barcodes import barcode_sequence, product_barcode
from portal_tools.product_import_conversion.service import (
    ProductImportConversionError, convert_bom, read_product_catalog,
)
from portal_tools.product_import_conversion.routes import (
    ProductImportConversionRouteDeps, register_product_import_conversion_routes,
)
from tests import test_product_import_conversion as fixtures


class ProductImportBarcodeTests(unittest.TestCase):
    setUp = fixtures.ProductImportConversionTests.setUp
    tearDown = fixtures.ProductImportConversionTests.tearDown
    _write_catalog = fixtures.ProductImportConversionTests._write_catalog
    _write_bom = fixtures.ProductImportConversionTests._write_bom
    _write_reference_bom = fixtures.ProductImportConversionTests._write_reference_bom
    _template_column = staticmethod(fixtures.ProductImportConversionTests._template_column)

    def _barcodes(self, result):
        workbook = load_workbook(io.BytesIO(result.import_template_bytes))
        sheet = workbook.worksheets[0]
        column = self._template_column(sheet, "barcode_barcode")
        values = [sheet.cell(row, column).value for row in range(4, sheet.max_row + 1)
                  if sheet.cell(row, column).value]
        workbook.close()
        return values

    def test_observed_pattern_legacy_prefix_and_digit_growth(self):
        today = date(2026, 9, 16)
        for barcode, code, expected in (
            ("P002662609163657", "P00266", 3657),
            ("C000592609163659", "C00059", 3659),
            ("A0077240109057", "A00001", 57),
            ("A0005026091610000", "A00050", 10000),
            ("8710126010396", "01039", None),
            ("A000502602303660", "A00050", None),
            ("A000502709163660", "A00050", None),
        ):
            self.assertEqual(barcode_sequence(barcode, code, today), expected)
        self.assertEqual(product_barcode("A00001", today, 1), "A00001260916001")

    def test_full_export_continuations_and_incorrect_dimension(self):
        path = self._write_catalog(self.root / "catalog.xlsx")
        workbook = load_workbook(path)
        sheet = workbook.active
        sheet.append([None] * 7 + ["A000502609163700"])
        workbook.save(path)
        workbook.close()
        stream = io.BytesIO()
        with zipfile.ZipFile(path) as source, zipfile.ZipFile(stream, "w") as target:
            for name in source.namelist():
                content = source.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    import re
                    content = re.sub(rb'<dimension ref="[^"]+"', b'<dimension ref="A1"', content)
                target.writestr(name, content)
        path.write_bytes(stream.getvalue())
        catalog = read_product_catalog(path)
        self.assertEqual(catalog.item_count, 7)
        self.assertEqual(catalog.next_barcode_sequence, 3701)

    def test_output_master_units_and_price_barcode_links(self):
        catalog = read_product_catalog(self._write_catalog(self.root / "catalog.xlsx"))
        result = convert_bom(self._write_bom(self.root / "bom.xlsx"), catalog,
                             barcode_day=date(2026, 9, 16))
        self.assertEqual(result.barcode_count, 5)
        self.assertEqual(self._barcodes(result), [
            "DA000242609163660", "DA000252609163661", "EA001312609163662",
            "F003852609163663", "F003852609163664",
        ])
        workbook = load_workbook(io.BytesIO(result.import_template_bytes))
        sheet = workbook.worksheets[0]
        column = lambda name: self._template_column(sheet, name)
        self.assertEqual(sheet.cell(7, column("barcode")).value, "F003852609163663")
        self.assertEqual(sheet.cell(7, column("barcode_unitid.name")).value, "m")
        self.assertEqual(sheet.cell(8, column("barcode_unitid.name")).value, "pcs")
        self.assertIsNone(sheet.cell(8, column("number")).value)
        self.assertEqual(sheet.cell(7, column("price_unitid.name")).value, "pcs")
        self.assertEqual(sheet.cell(7, column("price_barcode")).value, "F003852609163664")
        self.assertIsNone(sheet.cell(4, column("price_purchaseprice")).value)
        self.assertIsNone(sheet.cell(4, column("price_barcode")).value)
        self.assertEqual(sheet.cell(7, column("barcode")).number_format, "@")
        workbook.close()

    def test_mesh_has_two_unit_prices_followed_by_another_product(self):
        catalog = read_product_catalog(self._write_catalog(self.root / "catalog.xlsx"))
        bom = self._write_reference_bom(self.root / "mesh.xlsx", [
            ["A", "三明治网", "", "", "m", 1], ["DA", "新织带", "", "", "m", 1],
        ], reference_header=None)
        result = convert_bom(bom, catalog)
        workbook = load_workbook(io.BytesIO(result.import_template_bytes))
        sheet = workbook.worksheets[0]
        column = lambda name: self._template_column(sheet, name)
        for row, unit in ((4, "m"), (5, "y")):
            self.assertEqual(sheet.cell(row, column("barcode_unitid.name")).value, unit)
            self.assertEqual(sheet.cell(row, column("price_unitid.name")).value, unit)
            self.assertEqual(sheet.cell(row, column("barcode_barcode")).value,
                             sheet.cell(row, column("price_barcode")).value)
        self.assertEqual(sheet.cell(6, column("number")).value, "DA00024")
        workbook.close()

    def test_missing_source_and_collision_fail_closed(self):
        catalog = read_product_catalog(self._write_catalog(self.root / "catalog.xlsx"))
        bom = self._write_bom(self.root / "bom.xlsx")
        for invalid in (replace(catalog, has_barcode_details=False),
                        replace(catalog, next_barcode_sequence=None)):
            with self.assertRaisesRegex(ProductImportConversionError, "完整引入模板"):
                convert_bom(bom, invalid)
        duplicate = "DA000242609163660"
        with self.assertRaisesRegex(ProductImportConversionError, "重复"):
            convert_bom(bom, replace(catalog, barcodes=catalog.barcodes | {duplicate}),
                        barcode_day=date(2026, 9, 16))

    def test_persistent_concurrent_reservations_and_source_refresh(self):
        state = self.root / "state"
        path = self._write_catalog(self.root / "catalog.xlsx")
        store.replace_current_catalog(state, path, path.name)
        bom = self._write_bom(self.root / "bom.xlsx")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: store.convert_current_bom(state, bom), range(2)))
        self.assertFalse(set(self._barcodes(results[0])) & set(self._barcodes(results[1])))
        ledger = state / store.BARCODE_SEQUENCE_FILENAME
        self.assertEqual(json.loads(ledger.read_text())["next_sequence"], 3670)
        store.replace_current_catalog(state, path, path.name)
        self.assertTrue(self._barcodes(store.convert_current_bom(state, bom))[0].endswith("3670"))
        # A new export ahead of the local ledger takes precedence.
        workbook = load_workbook(path)
        workbook.active.cell(2, 8, "A003852609163800")
        workbook.save(path)
        workbook.close()
        store.replace_current_catalog(state, path, path.name)
        self.assertTrue(self._barcodes(store.convert_current_bom(state, bom))[0].endswith("3801"))
        ledger.write_text("{broken")
        with self.assertRaisesRegex(ProductImportConversionError, "流水号记录损坏"):
            store.convert_current_bom(state, bom)

    def test_reservation_write_failure_produces_no_download(self):
        state = self.root / "state"
        path = self._write_catalog(self.root / "catalog.xlsx")
        store.replace_current_catalog(state, path, path.name)
        bom = self._write_bom(self.root / "bom.xlsx")
        with mock.patch.object(store, "_atomic_write_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.convert_current_bom(state, bom)

    def test_http_upload_zip_has_barcodes_and_retry_reserves_new_numbers(self):
        state = self.root / "state"
        path = self._write_catalog(self.root / "catalog.xlsx")
        store.replace_current_catalog(state, path, path.name)
        bom = self._write_bom(self.root / "bom.xlsx")
        app = Flask(__name__)
        app.secret_key = "test-only"
        events = []

        def save(upload, directory, label):
            target = directory / "bom.xlsx"
            upload.save(target)
            return target

        deps = ProductImportConversionRouteDeps(
            runtime_dir=state, tool_map={}, script_directory=lambda: {},
            base_template_context=lambda _: {}, catalog_entry_by_key=lambda *a, **k: None,
            official_catalog_key=lambda v: v, tool_route=lambda _: "", tool_usage_guide=lambda _: {},
            set_audit_context=lambda **k: None, save_uploaded_workbook=save,
            record_tool_run_event=lambda **k: events.append(k),
            send_archived_bytes=lambda content, **k: Response(content, mimetype=k["mimetype"]),
        )
        register_product_import_conversion_routes(app, deps)
        client = app.test_client()
        first_codes = None
        for _ in range(2):
            response = client.post("/product-import-conversion/convert", data={
                "bom_file": (io.BytesIO(bom.read_bytes()), "bom.xlsx"),
            })
            self.assertEqual(response.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                name = next(n for n in archive.namelist() if "新增商品" in n)
                result = mock.Mock(import_template_bytes=archive.read(name))
                codes = set(self._barcodes(result))
                self.assertEqual(len(codes), 5)
                if first_codes:
                    self.assertFalse(first_codes & codes)
                first_codes = codes
        self.assertEqual(events[-1]["metadata"]["barcode_count"], 5)
