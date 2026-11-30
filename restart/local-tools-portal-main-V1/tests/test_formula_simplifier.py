from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest

from flask import Flask, Response
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as WorksheetImage
from PIL import Image as PillowImage

from portal_tools.miscellaneous.routes import MiscellaneousRouteDeps, register_miscellaneous_routes
from processors.formula_simplifier import formula_simplifier_output_name, simplify_formula_workbook


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


from deploy.output_fixtures import completed_formula_template as _completed_formula_template


class FormulaSimplifierTests(unittest.TestCase):
    def test_output_name_uses_the_source_stem(self) -> None:
        self.assertEqual(formula_simplifier_output_name("  完成报价.v2.xltx  "), "完成报价.v2-新.xlsx")

    def test_invalid_excel_package_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "损坏报价.xlsx"
            source_path.write_bytes(b"not an excel package")
            with self.assertRaisesRegex(ValueError, "不是有效的 Excel 工作簿"):
                simplify_formula_workbook(source_path)

    def test_missing_sections_are_rejected(self) -> None:
        workbook = Workbook()
        workbook.active["A1"] = "不是报价模板"
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "缺少分区.xlsx"
            workbook.save(source_path)
            workbook.close()
            with self.assertRaisesRegex(ValueError, "缺少分区标记"):
                simplify_formula_workbook(source_path)

    def test_template_without_main_materials_is_rejected(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        sheet["B10"] = None
        sheet["B12"] = None
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "空主料.xlsx"
            workbook.save(source_path)
            workbook.close()
            with self.assertRaisesRegex(ValueError, "没有可输出的已填写材料"):
                simplify_formula_workbook(source_path)

    def test_all_unused_main_rows_and_their_loss_cells_are_removed(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        sheet["J11"] = None
        sheet["K11"] = None
        sheet["L11"] = None
        sheet["M11"] = None
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "主料中间留空.xlsx"
            workbook.save(source_path)
            workbook.close()
            result = simplify_formula_workbook(source_path)

        self.assertEqual(result.removed_main_rows, 4)
        output = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        sheet = output["复合物料"]
        self.assertEqual(sheet["B10"].value, "主体面料")
        self.assertEqual(sheet["B11"].value, "包边织带")
        self.assertEqual(sheet["F11"].value, 0.05)
        self.assertEqual(sheet["F11"].number_format, "0%")
        self.assertEqual(sheet["A12"].value, "配件信息")
        output.close()

    def test_main_usage_distinguishes_area_length_and_piece_materials(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        sheet["B13"] = "塑胶扣"
        sheet["F13"] = 0.01
        sheet["H13"] = 0.09
        sheet["J13"] = "扣伴"
        sheet["M13"] = 2
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "三种主料.xlsx"
            workbook.save(source_path)
            workbook.close()
            result = simplify_formula_workbook(source_path)

        output = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        sheet = output["复合物料"]
        self.assertEqual(
            sheet["N10"].value,
            "=K10*L10*M10/10000",
        )
        self.assertEqual(
            sheet["N12"].value,
            "=K12*M12/100",
        )
        self.assertEqual(
            sheet["N13"].value,
            "=M13",
        )
        output.close()

    def test_formula_that_still_uses_deleted_helper_columns_fails_closed(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        sheet["T32"] = "=Q10+1"
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "残留辅助引用.xlsx"
            workbook.save(source_path)
            workbook.close()
            with self.assertRaisesRegex(ValueError, "仍有公式引用这些列"):
                simplify_formula_workbook(source_path)

    def test_subtotal_and_freight_formulas_remain_when_prices_are_blank(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        sheet["H18"] = None
        sheet["G23"] = None
        sheet["G24"] = None
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "暂未填写单价.xlsx"
            workbook.save(source_path)
            workbook.close()
            result = simplify_formula_workbook(source_path)

        output = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        sheet = output["复合物料"]
        self.assertEqual(sheet["I15"].value, "=G15*H15")
        self.assertEqual(sheet["H20"].value, "=((C20/100+D20/100)*2+0.05)*(D20/200+E20/100+0.05)*G20")
        self.assertEqual(sheet["I20"].value, "=H20/F20")
        self.assertEqual(sheet["H21"].value, "=(C21/100+D21/100+0.08)*(D21/200+E21/100+0.04)*G21")
        self.assertEqual(sheet["I21"].value, "=H21/F21")
        self.assertEqual(sheet["J26"].value, "=C21*D21*E21/1000000/F21*80")
        output.close()

    def test_embedded_product_image_is_preserved(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            image_data = io.BytesIO()
            PillowImage.new("RGB", (24, 18), "blue").save(image_data, format="PNG")
            image_data.seek(0)
            sheet.add_image(WorksheetImage(image_data), "F4")
            source_path = root / "带图片报价.xlsx"
            workbook.save(source_path)
            workbook.close()
            image_data.close()
            result = simplify_formula_workbook(source_path)

        output = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        self.assertEqual(len(output["复合物料"]._images), 1)
        self.assertEqual(output["复合物料"]._images[0].width, 24)
        self.assertEqual(output["复合物料"]._images[0].height, 18)
        output.close()

    def test_completed_template_becomes_short_formula_main_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "已完成公式.xltx"
            source_path.write_bytes(_completed_formula_template())
            result = simplify_formula_workbook(source_path)

        self.assertEqual(result.output_name, "已完成公式-新.xlsx")
        self.assertEqual(result.main_material_rows, 2)
        self.assertEqual(result.removed_main_rows, 3)

        workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        self.assertEqual(workbook.sheetnames, ["复合物料"])
        sheet = workbook.active
        self.assertEqual(sheet["O9"].value, "真实用量")
        self.assertEqual(sheet["P9"].value, "备注")
        self.assertEqual(sheet["O10"].value, "=N10/(D10-3)*100")
        self.assertEqual(sheet["P10"].value, "前幅压模")
        self.assertEqual(sheet["O12"].value, "=N12")
        self.assertEqual(sheet["P12"].value, "直切")
        self.assertEqual(sheet["E10"].value, "=SUM(O10:O11)")
        self.assertEqual(sheet["G10"].value, "=E10*(1+F10)")
        self.assertEqual(sheet["I10"].value, "=G10*H10")
        self.assertEqual(sheet["N10"].value, "=K10*L10*M10/10000")
        self.assertEqual(sheet["N11"].value, "=K11*L11*M11/10000")
        self.assertEqual(sheet["O11"].value, "=N11/(D10-3)*100")
        self.assertEqual(sheet["F11"].value, None)
        self.assertEqual(sheet["H11"].value, None)
        self.assertEqual(sheet["I11"].value, None)
        self.assertEqual(sheet["E12"].value, "=SUM(O12:O12)")
        self.assertEqual(sheet["N12"].value, "=K12*M12/100")
        self.assertEqual(sheet["A13"].value, "配件信息")
        self.assertEqual(sheet["G15"].value, "=E15*(1+F15)")
        self.assertEqual(sheet["I15"].value, "=G15*H15")
        self.assertEqual(sheet["E16"].value, "=(2*D21+C21+7*6)*2/100/F21")
        self.assertEqual(sheet["F16"].value, "=3%")
        self.assertEqual(sheet["F15"].number_format, "0%")
        self.assertEqual(sheet["F16"].number_format, "0%")
        self.assertEqual(sheet["G16"].value, "=E16*(1+F16)")
        self.assertEqual(sheet["H16"].value, "=3.8/100")
        self.assertEqual(sheet["I16"].value, "=G16*H16")
        self.assertEqual(sheet["H20"].value, "=((C20/100+D20/100)*2+0.05)*(D20/200+E20/100+0.05)*G20")
        self.assertEqual(sheet["I20"].value, "=H20/F20")
        self.assertEqual(sheet["H21"].value, "=(C21/100+D21/100+0.08)*(D21/200+E21/100+0.04)*G21")
        self.assertEqual(sheet["I21"].value, "=H21/F21")
        self.assertEqual(sheet["I22"].value, "=SUM(I10:I21)")
        self.assertEqual(sheet["J25"].value, "=I22")
        self.assertEqual(sheet["J26"].value, "=C21*D21*E21/1000000/F21*80")
        self.assertEqual(sheet["J29"].value, "=1.1*SUM(J25:J27)+2.2*J28")
        self.assertEqual(sheet["S27"].value, "=SUM(J25:J27)")
        self.assertEqual(sheet["S28"].value, "=B28*1.5")
        self.assertEqual(sheet["S29"].value, "=SUM(S27:S28)")
        self.assertEqual(workbook.calculation.calcMode, "auto")
        self.assertTrue(workbook.calculation.fullCalcOnLoad)
        self.assertTrue(workbook.calculation.forceFullCalc)

    def test_accessory_security_label_is_renamed(self) -> None:
        workbook = load_workbook(io.BytesIO(_completed_formula_template()), data_only=False)
        sheet = workbook["复合物料"]
        sheet["B18"] = "防伪标（带印刷）"
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "防盗标名称.xlsx"
            workbook.save(source_path)
            workbook.close()
            result = simplify_formula_workbook(source_path)

        output = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        self.assertEqual(output["复合物料"]["B15"].value, "防盗标（带印刷）")
        output.close()

    def test_route_accepts_xltx_and_records_the_generated_file(self) -> None:
        app = Flask(__name__)
        app.config["SECRET_KEY"] = "test"
        events: list[dict[str, object]] = []
        contexts: list[dict[str, str]] = []

        def save_uploaded_workbook(upload, target_dir: Path, _label: str) -> Path:
            target_dir.mkdir(parents=True, exist_ok=True)
            path = target_dir / upload.filename
            upload.save(path)
            return path

        def send_archived_bytes(data: bytes, *, download_name: str, mimetype: str, **_kwargs):
            response = Response(data, mimetype=mimetype)
            response.headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
            return response

        register_miscellaneous_routes(
            app,
            MiscellaneousRouteDeps(
                set_audit_context=lambda **kwargs: contexts.append(kwargs),
                save_uploaded_workbook=save_uploaded_workbook,
                record_tool_run_event=lambda **kwargs: events.append(kwargs),
                send_archived_bytes=send_archived_bytes,
            ),
        )

        response = app.test_client().post(
            "/run/formula-simplifier",
            data={"formula_template_file": (io.BytesIO(_completed_formula_template()), "报价.xltx")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, EXCEL_MIMETYPE)
        self.assertIn("-新.xlsx", response.headers["Content-Disposition"])
        self.assertEqual(contexts[-1]["tool_key"], "formula_simplifier")
        self.assertEqual(events[-1]["status"], "success")
        self.assertEqual(events[-1]["output_names"], ["报价-新.xlsx"])

    def test_route_rejects_an_unsupported_extension_and_records_failure(self) -> None:
        app = Flask(__name__)
        app.config["SECRET_KEY"] = "test"
        events: list[dict[str, object]] = []
        app.add_url_rule(
            "/tools/<tool_id>",
            endpoint="tool_page",
            view_func=lambda tool_id: tool_id,
        )
        register_miscellaneous_routes(
            app,
            MiscellaneousRouteDeps(
                set_audit_context=lambda **_kwargs: None,
                save_uploaded_workbook=lambda *_args, **_kwargs: Path("unused"),
                record_tool_run_event=lambda **kwargs: events.append(kwargs),
                send_archived_bytes=lambda *_args, **_kwargs: Response(),
            ),
        )

        response = app.test_client().post(
            "/run/formula-simplifier",
            data={"formula_template_file": (io.BytesIO(b"legacy"), "报价.xls")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/tools/formula_simplifier"))
        self.assertEqual(events[-1]["tool_key"], "formula_simplifier")
        self.assertEqual(events[-1]["status"], "failed")
        self.assertIn(".xlsx", events[-1]["error_message"])


if __name__ == "__main__":
    unittest.main()
