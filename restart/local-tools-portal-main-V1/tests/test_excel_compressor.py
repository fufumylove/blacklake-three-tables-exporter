from __future__ import annotations

from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from flask import Flask, Response
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as SpreadsheetImage
from openpyxl.styles import PatternFill
from PIL import Image

from catalog.official_tools import TOOL_CATALOG
from catalog.renderers import get_tool_renderer
from portal_tools.quality.routes import QualityToolRouteDeps, register_quality_tool_routes
from processors.excel_compressor import MIB, compress_excel_workbook


def _basic_workbook_bytes() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "验货报告"
    sheet["A1"] = "数量"
    sheet["B1"] = "单价"
    sheet["C1"] = "金额"
    sheet["A2"] = 12
    sheet["B2"] = 8.5
    sheet["C2"] = "=A2*B2"
    sheet["A1"].fill = PatternFill("solid", fgColor="D9EAD3")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def _large_image_workbook(path: Path) -> None:
    image = Image.effect_noise((1800, 1400), 96).convert("RGB")
    image_bytes = BytesIO()
    image.save(image_bytes, format="PNG", compress_level=1)
    image.close()
    image_bytes.seek(0)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "验货报告"
    sheet["A1"] = "数量"
    sheet["B1"] = "单价"
    sheet["C1"] = "金额"
    sheet["A2"] = 12
    sheet["B2"] = 8.5
    sheet["C2"] = "=A2*B2"
    sheet["A1"].fill = PatternFill("solid", fgColor="D9EAD3")
    sheet.add_image(SpreadsheetImage(image_bytes), "E2")
    workbook.save(path)
    workbook.close()
    image_bytes.close()


class ExcelCompressorProcessorTests(unittest.TestCase):
    def test_large_images_are_compressed_without_rewriting_sheet_xml(self) -> None:
        with tempfile.TemporaryDirectory(prefix="excel-compressor-test-") as tmpdir:
            source_path = Path(tmpdir) / "验货报告.xlsx"
            _large_image_workbook(source_path)

            with ZipFile(source_path) as source_zip:
                original_sheet = source_zip.read("xl/worksheets/sheet1.xml")
                original_styles = source_zip.read("xl/styles.xml")

            result = compress_excel_workbook(source_path, target_size_bytes=2 * MIB)

            self.assertLess(result.compressed_size, result.original_size)
            self.assertTrue(result.target_reached)
            self.assertEqual(result.large_image_count, 1)
            self.assertEqual(result.compressed_image_count, 1)
            self.assertGreater(result.saved_percent, 25)

            with ZipFile(BytesIO(result.workbook_bytes)) as compressed_zip:
                self.assertIsNone(compressed_zip.testzip())
                self.assertEqual(compressed_zip.read("xl/worksheets/sheet1.xml"), original_sheet)
                self.assertEqual(compressed_zip.read("xl/styles.xml"), original_styles)
                self.assertTrue(any(name.endswith(".jpg") for name in compressed_zip.namelist()))

            checked = load_workbook(BytesIO(result.workbook_bytes), data_only=False)
            checked_sheet = checked["验货报告"]
            self.assertEqual(checked_sheet["C2"].value, "=A2*B2")
            self.assertEqual(checked_sheet["A1"].fill.fgColor.rgb, "00D9EAD3")
            self.assertEqual(len(checked_sheet._images), 1)
            checked.close()

    def test_small_workbook_uses_lossless_repack(self) -> None:
        with tempfile.TemporaryDirectory(prefix="excel-compressor-small-") as tmpdir:
            source_path = Path(tmpdir) / "small.xlsx"
            source_path.write_bytes(_basic_workbook_bytes())

            result = compress_excel_workbook(source_path, target_size_bytes=5 * MIB)

            self.assertTrue(result.target_reached)
            self.assertEqual(result.strategy, "zip-only")
            self.assertEqual(result.large_image_count, 0)
            checked = load_workbook(BytesIO(result.workbook_bytes), data_only=False)
            self.assertEqual(checked["验货报告"]["C2"].value, "=A2*B2")
            checked.close()


class ExcelCompressorPortalTests(unittest.TestCase):
    def test_catalog_renderer_and_route_contract(self) -> None:
        tool = next(item for item in TOOL_CATALOG if item["id"] == "excel_compressor")
        self.assertEqual(tool["department"], "quality")
        self.assertEqual(tool["run_endpoint"], "run_excel_compressor")
        self.assertEqual(get_tool_renderer(tool["kind"]).template, "excel_compressor.html")

        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="excel-compressor-test")
        events: list[dict[str, object]] = []

        def save_upload(upload, target_dir: Path, _label: str) -> Path:
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / "source.xlsx"
            upload.save(target)
            return target

        def send_result(data: bytes, **kwargs):
            response = Response(data, mimetype=str(kwargs["mimetype"]))
            response.headers["Content-Disposition"] = 'attachment; filename="compressed.xlsx"'
            for key, value in dict(kwargs.get("extra_headers") or {}).items():
                response.headers[key] = value
            return response

        deps = QualityToolRouteDeps(
            runtime=None,  # type: ignore[arg-type]
            tool_map={"excel_compressor": tool},
            script_directory=lambda: {},
            base_template_context=lambda _tool: {},
            catalog_entry_by_key=lambda _catalog, _key: None,
            official_catalog_key=lambda key: key,
            tool_route=lambda _tool: "",
            tool_usage_guide=lambda _tool: [],
            set_audit_context=lambda **_kwargs: None,
            save_uploaded_workbook=save_upload,
            save_uploaded_pdf=save_upload,
            record_tool_run_event=lambda **kwargs: events.append(kwargs),
            send_archived_bytes=send_result,
            generated_file_archive_dir=Path("/tmp"),
            download_archived_user_file=lambda *_args, **_kwargs: None,
            current_user_id=lambda: 1,
        )
        register_quality_tool_routes(app, deps)

        response = app.test_client().post(
            "/run/excel-compressor",
            data={"target_mb": "20", "excel_file": (BytesIO(_basic_workbook_bytes()), "验货报告.xlsx")},
            content_type="multipart/form-data",
            headers={"X-Requested-With": "excel-compressor"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Excel-Target-Reached"], "1")
        self.assertGreater(int(response.headers["X-Excel-Original-Bytes"]), 0)
        self.assertGreater(int(response.headers["X-Excel-Compressed-Bytes"]), 0)
        self.assertEqual(int(response.headers["X-Excel-Target-Bytes"]), 8 * MIB)
        self.assertEqual(events[-1]["status"], "success")

        oversized_result = SimpleNamespace(
            original_size=12 * MIB,
            compressed_size=9 * MIB,
            target_size=8 * MIB,
            target_reached=False,
        )
        with patch("portal_tools.quality.routes.compress_excel_workbook", return_value=oversized_result):
            failed_response = app.test_client().post(
                "/run/excel-compressor",
                data={"target_mb": "8", "excel_file": (BytesIO(_basic_workbook_bytes()), "无法达标.xlsx")},
                content_type="multipart/form-data",
                headers={"X-Requested-With": "excel-compressor"},
            )

        self.assertEqual(failed_response.status_code, 400)
        self.assertNotIn("attachment", failed_response.headers.get("Content-Disposition", ""))
        self.assertIn("没有生成超标下载文件", failed_response.get_data(as_text=True))
        self.assertEqual(events[-1]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
