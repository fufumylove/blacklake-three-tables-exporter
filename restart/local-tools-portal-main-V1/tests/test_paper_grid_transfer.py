from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest

from flask import Flask, Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from portal_tools.miscellaneous.routes import MiscellaneousRouteDeps, register_miscellaneous_routes
from processors.paper_grid_transfer import HEADER_VALUES, transfer_paper_grid_workbook


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _build_source_workbook() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "复合物料"
    sheet.merge_cells("B1:P1")
    sheet["B1"] = "测试纸格"
    sheet["B2"] = "TEST-001"
    sheet["B3"] = "基本信息"
    sheet["B4"] = "基础资料"
    sheet["B5"] = "款号"
    sheet["B6"] = "规格"
    sheet["B7"] = "备注"
    sheet["B8"] = "主料信息"

    for column in range(2, 17):
        sheet.cell(row=9, column=column).value = 0
    sheet["B10"] = "旧表头"

    sheet["B11"] = "M001"
    sheet["C11"] = "面料"
    sheet["D11"] = "黑色"
    sheet["E11"] = 103
    sheet["F11"] = "=SUM(O11:O12)"
    sheet["G11"] = 0.05
    sheet["H11"] = 1
    sheet["I11"] = 12
    sheet["J11"] = 12
    sheet["K11"] = "正面"
    sheet["L11"] = 10
    sheet["M11"] = 20
    sheet["N11"] = 2
    sheet["O11"] = 0.04
    sheet["P11"] = "主料"

    sheet["B12"] = "M002"
    sheet["C12"] = "辅料"
    sheet["G12"] = 0.1
    sheet["H12"] = 9
    sheet["J12"] = 7
    sheet["K12"] = "内袋"
    sheet["N12"] = 1
    sheet["P12"] = "应清空损耗、实际用量和小计"

    for column in range(2, 17):
        sheet.cell(row=13, column=column).value = "N/A"
    sheet["B14"] = "配件信息"
    sheet["B15"] = "配件"
    for column in range(2, 17):
        sheet.cell(row=16, column=column).value = "0%"
    sheet["B17"] = "装箱信息"
    sheet["B18"] = "包装材料"
    sheet["B19"] = "规格"

    for row, cached_price in ((20, 0.0175), (21, 0.016)):
        sheet.cell(row=row, column=2).value = f"PKG-{row}"
        sheet.cell(row=row, column=4).value = 40
        sheet.cell(row=row, column=5).value = 30
        sheet.cell(row=row, column=6).value = 20
        sheet.cell(row=row, column=7).value = 5
        sheet.cell(row=row, column=8).value = 7
        price_cell = sheet.cell(row=row, column=9)
        price_cell.value = cached_price
        price_cell.number_format = '"¥"#,##0.00'
    sheet["B22"] = "包装合计"
    sheet["B23"] = "制作成本"
    sheet["B24"] = "成本备注"
    sheet["B25"] = "尾部信息"

    fill = PatternFill(fill_type="solid", fgColor="FFFF00")
    for row in range(10, 13):
        for column in range(2, 17):
            sheet.cell(row=row, column=column).fill = fill

    other_sheet = workbook.create_sheet("刀模")
    other_sheet["A1"] = "必须保留"

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _build_formula_template_workbook() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "最新版模板"
    sheet.merge_cells("B1:P1")
    sheet["B1"] = "最新版公式模板"
    sheet["B2"] = "TEST-FORMULA-001"
    sheet["B3"] = "基本信息"
    sheet["B4"] = "基础资料"
    sheet["B5"] = "款号"
    sheet["B6"] = "规格"
    sheet["B7"] = "备注"
    sheet["B8"] = "主料信息"

    for column in range(2, 17):
        sheet.cell(row=9, column=column).value = 0
    for column, value in enumerate(HEADER_VALUES, start=2):
        sheet.cell(row=10, column=column).value = value

    sheet["B11"] = "M001"
    sheet["C11"] = "第一种面料"
    sheet["E11"] = 145
    sheet["K11"] = "侧片"
    sheet["L11"] = 26
    sheet["M11"] = 24
    sheet["N11"] = 2
    sheet["O11"] = 0.125

    sheet["K12"] = "底片"
    sheet["L12"] = 23
    sheet["M12"] = 12
    sheet["N12"] = 1
    sheet["O12"] = 0.028

    sheet["B13"] = "M002"
    sheet["C13"] = "第二种面料"
    sheet["K13"] = "手提"
    sheet["L13"] = 30
    sheet["M13"] = 100
    sheet["N13"] = 1
    sheet["O13"] = 0.3

    sheet["K14"] = "包边"
    sheet["L14"] = "20mm"
    sheet["M14"] = 100
    sheet["N14"] = 1
    sheet["O14"] = 0.2

    for row in range(11, 20):
        if row == 11:
            sheet.cell(row=row, column=1).value = f'=IF(LEN(TRIM(C{row}))>0,ROW(),"")'
        else:
            sheet.cell(row=row, column=1).value = (
                f'=IF(LEN(TRIM(C{row}))>0,ROW(),IF(A{row - 1}="","",A{row - 1}))'
            )
        sheet.cell(row=row, column=6).value = (
            f'=IF(A{row}<>ROW(),"",SUMIF($A$11:$A$19,ROW(),$O$11:$O$19))'
        )
        sheet.cell(row=row, column=7).value = 0.05
        sheet.cell(row=row, column=8).value = f'=IF(F{row}="",0,F{row}*(1+G{row}))'
        sheet.cell(row=row, column=9).value = f'=IF(F{row}="","",0)'
        sheet.cell(row=row, column=10).value = f'=IF(I{row}="",0,H{row}*I{row})'

    fill = PatternFill(fill_type="solid", fgColor="FFC000")
    for row in range(10, 20):
        for column in range(7, 12):
            sheet.cell(row=row, column=column).fill = fill

    sheet["B20"] = "配件信息"
    sheet["B21"] = "配件表头"
    sheet["B22"] = "配件内容"
    sheet["B23"] = "装箱信息"
    sheet["B24"] = "包装材料"
    sheet["B25"] = "规格"
    sheet["B26"] = "纸箱"
    sheet["D26"] = 40
    sheet["E26"] = 30
    sheet["F26"] = 20
    sheet["G26"] = 5
    sheet["H26"] = 7
    sheet["I26"] = 0
    sheet["B27"] = "包装合计"
    sheet["B28"] = "制作成本"
    sheet["B29"] = "成本备注"
    sheet["B30"] = "尾部信息"

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


class PaperGridTransferTests(unittest.TestCase):
    def test_transfer_matches_original_tool_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "测试纸格.xlsx"
            source_path.write_bytes(_build_source_workbook())

            result = transfer_paper_grid_workbook(source_path)

        self.assertEqual(result.output_name, "测试纸格-新.xlsx")
        self.assertEqual(result.removed_rows, 3)
        self.assertEqual(result.main_material_rows, 3)
        self.assertEqual(result.packaging_rows, 2)

        workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        sheet = workbook["复合物料"]
        self.assertEqual(workbook.sheetnames, ["复合物料", "刀模"])
        self.assertEqual(workbook["刀模"]["A1"].value, "必须保留")
        self.assertIn("A1:O1", {str(item) for item in sheet.merged_cells.ranges})
        self.assertEqual(sheet["A1"].value, "测试纸格")

        self.assertEqual([sheet.cell(row=9, column=column).value for column in range(1, 16)], list(HEADER_VALUES))
        self.assertEqual(
            sheet["E10"].value,
            "=IFERROR((SUM(N10:N11))/(D10-3)*100,0)",
        )
        self.assertEqual(
            sheet["G10"].value,
            '=IFERROR(IF(E10="",0,E10*(1+F10)),0)',
        )
        self.assertEqual(
            sheet["N10"].value,
            "=IFERROR(K10*L10*M10/10000,0)",
        )
        self.assertEqual(sheet["K11"].value, 100)
        self.assertEqual(sheet["L11"].value, 100)
        self.assertEqual(sheet["F10"].value, 0.05)
        self.assertEqual(sheet["F11"].value, 0.05)
        self.assertEqual(sheet["F11"].number_format, "0%")
        self.assertIsNone(sheet["G11"].value)
        self.assertIsNone(sheet["I11"].value)

        self.assertEqual(sheet["G17"].value, 0.02)
        self.assertEqual(sheet["G18"].value, 0.02)
        self.assertEqual(sheet["H15"].value, "单价")
        self.assertEqual(sheet["I15"].value, "小计")
        self.assertEqual(
            sheet["H17"].value,
            "=((C17/100 + D17/100)*2 + 0.05)*(D17/200 + E17/100 + 0.05)*G17",
        )
        self.assertEqual(sheet["I17"].value, "=H17/F17")
        self.assertEqual(sheet["I19"].value, "=SUM(I9:I18)")
        self.assertEqual(sheet["J22"].value, "=I19")
        self.assertIn("¥", sheet["H10"].number_format)
        self.assertIn("¥", sheet["I10"].number_format)
        self.assertIn("¥", sheet["H17"].number_format)
        self.assertIn("¥", sheet["I19"].number_format)

        self.assertEqual(sheet["A9"].font.name, "微软雅黑")
        self.assertEqual(sheet["A9"].font.sz, 10)
        self.assertTrue(sheet["A9"].font.bold)
        self.assertEqual(sheet["A9"].alignment.horizontal, "center")
        self.assertEqual(sheet["A9"].alignment.vertical, "center")
        self.assertEqual(sheet["E11"].number_format, "0.000")
        self.assertIsNone(sheet["A10"].fill.fill_type)
        self.assertEqual(workbook.calculation.calcMode, "auto")
        self.assertTrue(workbook.calculation.fullCalcOnLoad)
        self.assertTrue(workbook.calculation.forceFullCalc)

    def test_formula_template_removes_trailing_rows_and_rebuilds_main_formulas(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "最新版模板.xlsx"
            source_path.write_bytes(_build_formula_template_workbook())

            result = transfer_paper_grid_workbook(source_path)

        self.assertEqual(result.removed_rows, 6)
        self.assertEqual(result.main_material_rows, 5)

        workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=False)
        sheet = workbook["最新版模板"]
        self.assertEqual(sheet["A14"].value, "配件信息")
        self.assertEqual(sheet["N9"].value, "用量/m2")

        self.assertEqual(
            sheet["E10"].value,
            "=IFERROR((SUM(N10:N11))/(D10-3)*100,0)",
        )
        self.assertIsNone(sheet["E11"].value)
        self.assertEqual(sheet["E12"].value, "=IFERROR(SUM(N12:N13),0)")
        self.assertIsNone(sheet["E13"].value)
        self.assertEqual(sheet["F10"].value, 0.05)
        self.assertEqual(sheet["F13"].value, 0.05)
        self.assertEqual(
            sheet["G10"].value,
            '=IFERROR(IF(E10="",0,E10*(1+F10)),0)',
        )
        self.assertEqual(
            sheet["G11"].value,
            '=IFERROR(IF(E11="",0,E11*(1+F11)),0)',
        )
        self.assertEqual(sheet["H10"].value, '=IFERROR(IF(E10="","",0),0)')
        self.assertEqual(sheet["H11"].value, '=IFERROR(IF(E11="","",0),0)')
        self.assertEqual(
            sheet["I10"].value,
            '=IFERROR(IF(H10="",0,G10*H10),0)',
        )
        self.assertEqual(
            sheet["I11"].value,
            '=IFERROR(IF(H11="",0,G11*H11),0)',
        )
        self.assertEqual(
            sheet["N10"].value,
            "=IFERROR(K10*L10*M10/10000,0)",
        )

        for row in range(9, 14):
            for column in range(6, 11):
                self.assertIsNone(sheet.cell(row=row, column=column).fill.fill_type)

        total_usage_formulas = [sheet.cell(row=row, column=5).value for row in range(10, 14)]
        self.assertTrue(
            all(
                not isinstance(formula, str) or ("$A$" not in formula and "$O$" not in formula)
                for formula in total_usage_formulas
            )
        )
        for row in range(10, 14):
            for column in (7, 8, 9, 14):
                formula = sheet.cell(row=row, column=column).value
                self.assertIsInstance(formula, str)
                self.assertTrue(formula.startswith("=IFERROR("), formula)

    def test_rejects_missing_boundaries(self) -> None:
        workbook = Workbook()
        workbook.active["B1"] = "不是纸格"
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "错误.xlsx"
            workbook.save(source_path)
            with self.assertRaisesRegex(ValueError, "缺少分区标记"):
                transfer_paper_grid_workbook(source_path)

    def test_rejects_non_xlsx_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "错误.xls"
            source_path.write_bytes(b"not an xlsx")
            with self.assertRaisesRegex(ValueError, "只支持 .xlsx"):
                transfer_paper_grid_workbook(source_path)


class MiscellaneousRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.secret_key = "paper-grid-test"
        self.events: list[dict[str, object]] = []

        @self.app.get("/tools/<tool_id>", endpoint="tool_page")
        def tool_page(tool_id: str):
            return tool_id

        def save_uploaded_workbook(upload, target_dir: Path, label: str) -> Path:
            self.assertEqual(label, "纸格 Excel")
            target = target_dir / Path(upload.filename).name
            upload.save(target)
            return target

        def send_archived_bytes(data: bytes, *, download_name: str, mimetype: str):
            response = Response(data, mimetype=mimetype)
            response.headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
            return response

        register_miscellaneous_routes(
            self.app,
            MiscellaneousRouteDeps(
                set_audit_context=lambda **kwargs: None,
                save_uploaded_workbook=save_uploaded_workbook,
                record_tool_run_event=lambda **kwargs: self.events.append(kwargs),
                send_archived_bytes=send_archived_bytes,
            ),
        )
        self.client = self.app.test_client()

    def test_route_returns_new_workbook_and_records_metrics(self) -> None:
        response = self.client.post(
            "/run/paper-grid-transfer",
            data={
                "paper_grid_file": (
                    io.BytesIO(_build_source_workbook()),
                    "测试纸格.xlsx",
                )
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, EXCEL_MIMETYPE)
        self.assertIn("测试纸格-新.xlsx", response.headers["Content-Disposition"])
        workbook = load_workbook(io.BytesIO(response.data), data_only=False)
        self.assertEqual(
            workbook["复合物料"]["N10"].value,
            "=IFERROR(K10*L10*M10/10000,0)",
        )
        self.assertEqual(workbook["复合物料"]["F10"].value, 0.05)
        self.assertIn("¥", workbook["复合物料"]["H10"].number_format)
        self.assertEqual(self.events[-1]["status"], "success")
        self.assertEqual(self.events[-1]["metadata"]["removed_rows"], 3)

    def test_route_rejects_wrong_extension(self) -> None:
        response = self.client.post(
            "/run/paper-grid-transfer",
            data={"paper_grid_file": (io.BytesIO(b"bad"), "纸格.xls")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/tools/paper_grid_transfer"))
        self.assertEqual(self.events[-1]["status"], "failed")
        self.assertIn("只支持 .xlsx", self.events[-1]["error_message"])


if __name__ == "__main__":
    unittest.main()
