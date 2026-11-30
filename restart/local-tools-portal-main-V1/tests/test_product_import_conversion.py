from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

from portal_tools.product_import_conversion import store as product_import_store
from portal_tools.product_import_conversion.service import (
    PRODUCT_TEMPLATE_PATH,
    ProductImportConversionError,
    convert_bom,
    read_product_catalog,
    read_purchase_order_references,
)
from portal_tools.product_import_conversion.store import (
    current_catalog_path,
    current_catalog_status,
    current_purchase_order_path,
    current_purchase_order_status,
    load_current_catalog,
    load_current_purchase_order_references,
    replace_current_catalog,
    replace_current_purchase_orders,
)


class ProductImportConversionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="product-import-conversion-test-")
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def _template_column(worksheet, field: str) -> int:
        suffix = f"# {field}"
        for cell in worksheet[3]:
            if isinstance(cell.value, str) and cell.value.strip().endswith(suffix):
                return cell.column
        raise AssertionError(f"模板缺少字段 {field}")

    def _write_catalog(self, path: Path, rows: list[list[object]] | None = None) -> Path:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "列表数据"
        worksheet.append(["图片", "商品编码", "商品名称", "商品类别", "规格型号", "计量单位", "描述", "条形码 # barcode_barcode"])
        for row in rows or [
            ["", "A00385", "已有面料", "面料（A)", "", "m", ""],
            ["", "DA00023", "已有织带", "织带（DA）", "", "m", ""],
            ["", "DA0102", "四位尾号织带", "织带（DA）", "", "m", ""],
            ["", "EA00130", "已有拉链", "拉链（EA）", "", "m", ""],
            ["", "EA0129", "四位尾号拉链", "拉链（EA）", "", "m", ""],
            ["", "F00384", "已有线", "线（F）", "", "m", ""],
            ["", "PP00031", "已有配件", "配件（PP）", "", "pcs", ""],
        ]:
            worksheet.append([*row, f"{row[1]}2609013659"])
        workbook.save(path)
        workbook.close()
        return path

    def _write_reference_catalog(self, path: Path) -> Path:
        """Write a complete-export-shaped catalog with explicit unit conversions.

        ``DA0091`` is intentionally a legacy four-digit suffix: it may be a
        purchase reference, but must not affect DA's five-digit continuation.
        """

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "sheet1（名称勿改）"
        worksheet.append(["商品 # bd_material"])
        worksheet.append(["请将鼠标移到灰色标题行查看字段录入要求"])
        worksheet.append([
            "*商品编码 # number",
            "*商品名称 # name.zh_CN",
            "商品类别.名称 # parent.name",
            "规格型号 # model.zh_CN",
            "*计量单位.名称 # baseunitid.name",
            "启用多单位 # ismulti_unit",
            "固定单位1.名称 # fixunit1.name",
            "换算系数1 # coefficient1",
            "换算单位1.名称 # conversionunitid1.name",
            "描述 # remark.zh_CN",
            "条形码 # barcode_barcode",
        ])
        worksheet.append(["A00001", "已有面料", "面料（A)", "", "m", "否", "", "", "", ""])
        worksheet.append(["DA00090", "已有织带", "织带（DA）", "", "m", "否", "", "", "", ""])
        worksheet.append(["DA0091", "参考织带-y", "织带（DA）", "", "m", "是", "y", 0.914, "m", ""])
        worksheet.append(["DA0092", "参考织带-m", "织带（DA）", "", "m", "否", "", "", "", ""])
        worksheet.append(["EB00090", "已有拉头", "拉头（EB）", "", "pcs", "否", "", "", "", ""])
        worksheet.append(["EB0091", "参考拉头-个", "拉头（EB）", "", "pcs", "是", "个", 1, "pcs", ""])
        worksheet.cell(4, 11, "A000012609013659")
        workbook.save(path)
        workbook.close()
        return path

    @staticmethod
    def _purchase_headers() -> list[str]:
        # These are the relevant headers from Kingdee's purchase-order export.
        return [
            "单据日期",
            "单据编号",
            "供应商",
            "审核状态",
            "单位",
            "商品编码",
            "商品名称",
            "含税单价",
        ]

    def _write_purchase_orders(self, path: Path, rows: list[list[object]]) -> Path:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "列表数据"
        worksheet.append(self._purchase_headers())
        for row in rows:
            worksheet.append(row)
        workbook.save(path)
        workbook.close()
        return path

    def _write_reference_bom(
        self,
        path: Path,
        rows: list[list[object]],
        *,
        reference_header: str | None = "参考材料",
    ) -> Path:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["客户信息", "KMART 040"])
        worksheet.append(["产品编号", "REFERENCE-001"])
        worksheet.append(["产品描述", "采购参考测试商品"])
        worksheet.append([])
        headers: list[object] = [
            "物料编码",
            "物料名称",
            "规格型号",
            "物料描述",
            "单位",
            "材料用量",
        ]
        if reference_header is not None:
            headers.append(reference_header)
        worksheet.append(headers)
        for row in rows:
            worksheet.append(row if reference_header is not None else row[:6])
        workbook.save(path)
        workbook.close()
        return path

    def _import_values_for_code(
        self,
        result,
        code: str,
        fields: tuple[str, ...] = ("venderid.name", "price_unitid.name", "price_purchaseprice"),
    ) -> tuple[object, ...]:
        workbook = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            worksheet = workbook["sheet1（名称勿改）"]
            row = self._row_for_code(worksheet, code)
            return tuple(worksheet.cell(row, self._template_column(worksheet, field)).value for field in fields)
        finally:
            workbook.close()

    def _write_bom(self, path: Path) -> Path:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["客户信息", "KMART 040"])
        worksheet.append(["产品编号", "TEST-001"])
        worksheet.append(["产品描述", "补码测试商品"])
        worksheet.append([])
        worksheet.append(["物料编码", "物料名称", "规格型号", "物料描述", "单位", "材料用量"])
        worksheet.append(["DA0102", "四位尾号织带", "", "已有", "m", 1])
        worksheet.append(["DA", "新织带", "1cm", "粉色", "m", 1])
        worksheet.append(["DA", "新织带", "1cm", "粉色", "m", 2])
        worksheet.append(["DA", "新织带", "2cm", "粉色", "m", 1])
        worksheet.append(["EA", "新拉链", "5#", "粉色", "m", 1])
        worksheet.append(["F", "202线#粉色", "202线，2730米/个", "粉色", "m", 1])
        worksheet.append(["PP00031", "已有配件", "", "", "pcs", 1])
        workbook.save(path)
        workbook.close()
        return path

    def _write_printed_300d_bom(self, path: Path) -> Path:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["客户信息", "KMART 040"])
        worksheet.append(["产品编号", "43808588"])
        worksheet.append(["产品描述", "午餐包（十件套 独角兽）（2026款）"])
        worksheet.append([])
        worksheet.append(["物料编码", "物料名称", "规格型号", "物料描述", "单位", "材料用量"])
        worksheet.append(["P", "300D细纹印花", "门幅147cm，2*2/130", "蓝色扎染（十件套 蓝色扎染2025）", "m", 0.153])
        worksheet.append(["P", "300D细纹印花", "门幅147cm，2*2/130", "藏青色（十件套 蓝色扎染2025）", "m", 0.03])
        worksheet.append(["A", "300D细纹/PVC-蓝色扎染", "门幅147cm，2*2/130", "蓝色扎染-午餐包（十件套 蓝色扎染）2025", "m", 0.153])
        worksheet.append(["A", "300D细纹/PVC-藏青色", "门幅147cm，2*2/130", "藏青色-午餐包（十件套 蓝色扎染）2025", "m", 0.03])
        worksheet.append(["A", "三明治网", "门幅137cm", "藏青色-午餐包（十件套 蓝色扎染）2025", "m", 0.01])
        workbook.save(path)
        workbook.close()
        return path

    def _write_priced_rules_bom(self, path: Path) -> Path:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["客户信息", "KMART 040"])
        worksheet.append(["产品编号", "RULE-001"])
        worksheet.append(["产品描述", "商品资料规则测试"])
        worksheet.append([])
        worksheet.append(["物料编码", "物料名称", "规格型号", "物料描述", "单位", "材料用量"])
        worksheet.append(["A", "300D细纹/PVC-粉色", "门幅147cm", "粉色", "m", 0.183])
        worksheet.append(["A", "三明治网", "门幅137cm", "粉色", "m", 0.01])
        worksheet.append(["P", "300D细纹印花", "门幅147cm", "粉色条纹", "m", 0.183])
        worksheet.append(["EA", "普通尼龙拉链-粉色", "5#", "粉色", "m", 0.707])
        worksheet.append(["EA", "金齿拉链", "5#", "金色", "m", 0.707])
        worksheet.append(["EA", "银齿拉链", "5#", "银色", "m", 0.707])
        worksheet.append(["EB", "短牌拉头-粉色", "5#", "粉色", "pcs", 1])
        worksheet.append(["EB", "长牌拉头反穿", "5#", "米白", "pcs", 1])
        worksheet.append(["EB", "D扣拉头", "5#", "黑色", "pcs", 1])
        worksheet.append(["EB", "短牌拉头", "5#", "未确认颜色", "pcs", 1])
        worksheet.append(["EB", "短牌拉头反穿-黑色", "5#", "黑色", "pcs", 1])
        worksheet.append(["EB", "波浪片拉头反穿", "5#", "黑色", "pcs", 1])
        worksheet.append(["F", "202线#粉色35", "202线，2730米/个", "粉色", "m", 0.6])
        worksheet.append(["X", "洗标#RULE-001", "55*32cm", "白底黑字", "pcs", 1])
        worksheet.append(["X", "彩卡#RULE-001", "115*160mm", "彩色", "pcs", 1])
        worksheet.append(["X", "吊牌#RULE-001", "50*80mm", "彩色", "pcs", 1])
        workbook.save(path)
        workbook.close()
        return path

    @staticmethod
    def _row_for_code(worksheet, code: str) -> int:
        for row_number in range(4, worksheet.max_row + 1):
            if worksheet.cell(row_number, 1).value == code:
                return row_number
        raise AssertionError(f"找不到商品编码 {code}")

    def test_five_digit_continuation_ignores_four_digit_codes_and_outputs_two_files(self) -> None:
        catalog = read_product_catalog(self._write_catalog(self.root / "catalog.xlsx"))
        self.assertEqual(catalog.next_numbers["DA"], 24)
        self.assertEqual(catalog.next_numbers["EA"], 131)

        result = convert_bom(self._write_bom(self.root / "bom.xlsx"), catalog)
        self.assertEqual(result.newly_allocated_count, 4)
        self.assertEqual(result.line_multi_unit_count, 1)
        self.assertEqual(result.completed_bom_name, "TEST-001_补码测试商品_完整BOM_补齐编号.xlsx")
        self.assertEqual(result.import_template_name, "TEST-001_补码测试商品_新增商品导入模板.xlsx")

        completed = load_workbook(io.BytesIO(result.completed_bom_bytes), data_only=True)
        try:
            sheet = completed.active
            self.assertEqual([sheet.cell(row, 1).value for row in range(6, 13)], [
                "DA0102", "DA00024", "DA00024", "DA00025", "EA00131", "F00385", "PP00031",
            ])
        finally:
            completed.close()

        imported = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            sheet = imported["sheet1（名称勿改）"]
            self.assertEqual([sheet.cell(row, 1).value for row in range(4, 8)], ["DA00024", "DA00025", "EA00131", "F00385"])
            self.assertEqual(sheet.cell(4, self._template_column(sheet, "parent.name")).value, "织带（DA）")
            self.assertEqual(sheet.cell(4, self._template_column(sheet, "checktype")).value, "普通")
            self.assertEqual(
                [
                    sheet.cell(4, self._template_column(sheet, "stockid.name")).value,
                    sheet.cell(4, self._template_column(sheet, "spaceid.name")).value,
                ],
                ["原辅料仓", "B区"],
            )
            self.assertEqual(
                [
                    sheet.cell(7, self._template_column(sheet, field)).value
                    for field in (
                        "baseunitid.name",
                        "ismulti_unit",
                        "fixunit1.name",
                        "coefficient1",
                        "conversionunitid1.name",
                        "purchaseunitid.name",
                        "saleunitid.name",
                        "storeunitid.name",
                    )
                ],
                ["m", "是", "pcs", 2730, "m", "pcs", "pcs", "pcs"],
            )
            self.assertEqual(sheet.cell(4, self._template_column(sheet, "remark")).value, "粉色")
        finally:
            imported.close()

    def test_complete_kingdee_template_structure_is_preserved(self) -> None:
        template = load_workbook(PRODUCT_TEMPLATE_PATH, data_only=False)
        try:
            expected_sheetnames = list(template.sheetnames)
            expected_states = [sheet.sheet_state for sheet in template.worksheets]
            self.assertEqual(len(expected_sheetnames), 36)
            self.assertEqual(template["sheet1（名称勿改）"].max_column, 185)
        finally:
            template.close()

        catalog = read_product_catalog(self._write_catalog(self.root / "catalog.xlsx"))
        result = convert_bom(self._write_bom(self.root / "bom.xlsx"), catalog)
        imported = load_workbook(io.BytesIO(result.import_template_bytes), data_only=False)
        try:
            self.assertEqual(imported.sheetnames, expected_sheetnames)
            self.assertEqual([sheet.sheet_state for sheet in imported.worksheets], expected_states)
            self.assertEqual(imported["sheet1（名称勿改）"].max_column, 185)
        finally:
            imported.close()

    def test_complete_code_must_exist_in_current_product_catalog(self) -> None:
        catalog = read_product_catalog(self._write_catalog(self.root / "catalog.xlsx"))
        bom = self._write_bom(self.root / "bom.xlsx")
        workbook = load_workbook(bom)
        workbook.active.cell(6, 1, "PP99999")
        workbook.save(bom)
        workbook.close()
        with self.assertRaisesRegex(ProductImportConversionError, "不在当前完整商品列表"):
            convert_bom(bom, catalog)

    def test_complete_kingdee_export_headers_are_accepted_as_catalog(self) -> None:
        path = self.root / "complete-export.xlsx"
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "sheet1"
        worksheet.append(["商品 # bd_material"])
        worksheet.append(["请将鼠标移到灰色标题行查看字段录入要求"])
        worksheet.append([
            "*商品编码 # number",
            "*商品名称 # name.zh_CN",
            "商品类别.名称 # parent.name",
            "规格型号 # model.zh_CN",
            "*计量单位.名称 # baseunitid.name",
            "描述 # remark.zh_CN",
        ])
        worksheet.append(["A00385", "完整导出面料", "面料（A)", "门幅147cm", "m", "粉色"])
        worksheet.append(["00002", "上机费", "", "", "次", ""])
        workbook.save(path)
        workbook.close()

        catalog = read_product_catalog(path)
        self.assertEqual(catalog.item_count, 2)
        self.assertEqual(catalog.items_by_code["A00385"].specification, "门幅147cm")
        self.assertEqual(catalog.items_by_code["A00385"].description, "粉色")
        self.assertEqual(catalog.items_by_code["00002"].code, "00002")
        self.assertEqual(catalog.next_numbers["A"], 386)

    def test_printed_300d_p_rows_append_the_matching_allocated_a_code(self) -> None:
        catalog = read_product_catalog(
            self._write_catalog(
                self.root / "printed-catalog.xlsx",
                [
                    ["", "A00246", "已有 300D 面料", "面料（A)", "", "m", ""],
                    ["", "P00114", "已有 300D 印花", "外协（P）", "", "m", ""],
                ],
            )
        )
        result = convert_bom(self._write_printed_300d_bom(self.root / "printed-bom.xlsx"), catalog)
        self.assertEqual(result.newly_allocated_count, 5)

        completed = load_workbook(io.BytesIO(result.completed_bom_bytes), data_only=True)
        try:
            sheet = completed.active
            self.assertEqual([sheet.cell(row, 1).value for row in range(6, 11)], [
                "P00115", "P00116", "A00247", "A00248", "A00249",
            ])
            self.assertEqual(sheet.cell(6, 4).value, "蓝色扎染（十件套 蓝色扎染2025）-A00247")
            self.assertEqual(sheet.cell(7, 4).value, "藏青色（十件套 蓝色扎染2025）-A00248")
        finally:
            completed.close()

        imported = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            sheet = imported["sheet1（名称勿改）"]
            self.assertEqual([sheet.cell(row, 1).value for row in range(4, 10)], [
                "A00247", "A00248", "A00249", None, "P00115", "P00116",
            ])
        finally:
            imported.close()

    def test_printed_300d_p_row_requires_one_matching_a_fabric_amount(self) -> None:
        catalog = read_product_catalog(
            self._write_catalog(
                self.root / "printed-catalog.xlsx",
                [
                    ["", "A00246", "已有 300D 面料", "面料（A)", "", "m", ""],
                    ["", "P00114", "已有 300D 印花", "外协（P）", "", "m", ""],
                ],
            )
        )
        bom = self._write_printed_300d_bom(self.root / "printed-bom.xlsx")
        workbook = load_workbook(bom)
        workbook.active.cell(8, 6, 0.154)
        workbook.save(bom)
        workbook.close()

        with self.assertRaisesRegex(ProductImportConversionError, "没有对应的 A 类 300D 面料"):
            convert_bom(bom, catalog)

    def test_user_confirmed_supplier_price_and_multi_unit_defaults(self) -> None:
        catalog = read_product_catalog(
            self._write_catalog(
                self.root / "rules-catalog.xlsx",
                [
                    ["", "A00385", "已有面料", "面料（A)", "", "m", ""],
                    ["", "EA00130", "已有拉链", "拉链（EA）", "", "m", ""],
                    ["", "EB00020", "已有拉头", "拉头（EB）", "", "pcs", ""],
                    ["", "F00384", "已有线", "线（F）", "", "m", ""],
                    ["", "P00114", "已有印花", "外协（P）", "", "m", ""],
                    ["", "X00590", "已有洗标", "洗标吊牌套卡彩卡（X）", "", "pcs", ""],
                ],
            )
        )
        result = convert_bom(self._write_priced_rules_bom(self.root / "rules-bom.xlsx"), catalog)

        imported = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            sheet = imported["sheet1（名称勿改）"]
            supplier_column = self._template_column(sheet, "venderid.name")
            price_unit_column = self._template_column(sheet, "price_unitid.name")
            purchase_price_column = self._template_column(sheet, "price_purchaseprice")

            expected_pricing = {
                "A00386": ("浙江奇龙塑胶有限公司", "m", 1.9),
                "EA00131": ("上海大马哈服饰有限公司", "m", 0.46),
                "EA00132": ("上海大马哈服饰有限公司", "m", 0.65),
                "EA00133": ("上海大马哈服饰有限公司", "m", 0.59),
                "EB00021": ("上海大马哈服饰有限公司", "pcs", 0.16),
                "EB00022": ("上海大马哈服饰有限公司", "pcs", 0.19),
                "EB00023": ("上海大马哈服饰有限公司", "pcs", 0.145),
                "EB00024": ("上海大马哈服饰有限公司", "pcs", 0.16),
                "EB00025": ("上海大马哈服饰有限公司", "pcs", 0.16),
                "F00385": ("宁波凯诚线业有限公司", "pcs", 5.2),
                "P00115": ("宁波市鄞州区邱隘宇洋服饰印花厂", "m", 3),
                "X00591": ("东钱湖度假区永峰印刷厂", "pcs", 0.025),
                "X00592": ("宁波融怡印刷包装有限公司", "pcs", 0.1),
                "X00593": ("宁波融怡印刷包装有限公司", "pcs", 0.05),
            }
            for code, (supplier, price_unit, purchase_price) in expected_pricing.items():
                row = self._row_for_code(sheet, code)
                self.assertEqual(sheet.cell(row, supplier_column).value, supplier)
                self.assertEqual(sheet.cell(row, price_unit_column).value, price_unit)
                self.assertEqual(sheet.cell(row, purchase_price_column).value, purchase_price)

            mesh_row = self._row_for_code(sheet, "A00387")
            self.assertEqual(
                [
                    sheet.cell(mesh_row, self._template_column(sheet, field)).value
                    for field in (
                        "baseunitid.name",
                        "ismulti_unit",
                        "fixunit1.name",
                        "coefficient1",
                        "conversionunitid1.name",
                        "purchaseunitid.name",
                        "saleunitid.name",
                        "storeunitid.name",
                        "auxunitid.name",
                        "billauxunitmatchtype",
                        "billauxunitid.name",
                    )
                ],
                ["m", "是", "y", 0.914, "m", "m", "m", "m", "y", "手工选择", "y"],
            )
            self.assertEqual(sheet.cell(mesh_row, supplier_column).value, "东莞市新隆纺织有限公司")
            self.assertEqual(sheet.cell(mesh_row, price_unit_column).value, "m")
            self.assertEqual(sheet.cell(mesh_row, purchase_price_column).value, 8.3479)
            self.assertIsNone(sheet.cell(mesh_row + 1, 1).value)
            self.assertIsNone(sheet.cell(mesh_row + 1, 2).value)
            self.assertEqual(sheet.cell(mesh_row + 1, price_unit_column).value, "y")
            self.assertEqual(sheet.cell(mesh_row + 1, purchase_price_column).value, 7.63)

            line_row = self._row_for_code(sheet, "F00385")
            self.assertEqual(
                [
                    sheet.cell(line_row, self._template_column(sheet, field)).value
                    for field in (
                        "baseunitid.name",
                        "ismulti_unit",
                        "fixunit1.name",
                        "coefficient1",
                        "conversionunitid1.name",
                        "purchaseunitid.name",
                        "saleunitid.name",
                        "storeunitid.name",
                        "auxunitid.name",
                        "billauxunitmatchtype",
                        "billauxunitid.name",
                    )
                ],
                ["m", "是", "pcs", 2730, "m", "pcs", "pcs", "pcs", "pcs", "手工选择", "pcs"],
            )

            unconfigured_eb_row = self._row_for_code(sheet, "EB00026")
            self.assertEqual(sheet.cell(unconfigured_eb_row, supplier_column).value, "上海大马哈服饰有限公司")
            self.assertIsNone(sheet.cell(unconfigured_eb_row, price_unit_column).value)
            self.assertIsNone(sheet.cell(unconfigured_eb_row, purchase_price_column).value)
        finally:
            imported.close()

    def test_purchase_reference_requires_explicit_final_column_full_code_and_supports_aliases(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "reference-catalog.xlsx"))
        purchase_references = read_purchase_order_references(
            self._write_purchase_orders(
                self.root / "purchase-orders.xlsx",
                [
                    # The DA0091 row deliberately inherits its document fields,
                    # matching the merged-cell shape of the Kingdee export.
                    ["2026-08-01", "PO-DA-001", "织带参考供应商", "已审核", "m", "DA00090", "已有织带", 1],
                    [None, None, None, None, "y", "DA0091", "参考织带-y", 0.45],
                ],
            )
        )

        legacy_result = convert_bom(
            self._write_reference_bom(
                self.root / "legacy-no-reference-column.xlsx",
                [["DA", "新织带", "1cm", "粉色", "m", 1, "DA0091"]],
                reference_header=None,
            ),
            catalog,
            purchase_references=purchase_references,
        )
        self.assertEqual(self._import_values_for_code(legacy_result, "DA00091"), (None, None, None))

        blank_result = convert_bom(
            self._write_reference_bom(
                self.root / "blank-reference.xlsx",
                [["DA", "新织带", "1cm", "粉色", "m", 1, ""]],
            ),
            catalog,
            purchase_references=purchase_references,
        )
        self.assertEqual(self._import_values_for_code(blank_result, "DA00091"), (None, None, None))

        for header in ("采购参考物料编码", "参考", "参考材料", "采购参考材料", "对应材料"):
            with self.subTest(reference_header=header):
                result = convert_bom(
                    self._write_reference_bom(
                        self.root / f"reference-{header}.xlsx",
                        [["DA", "新织带", "1cm", "粉色", "m", 1, "DA0091"]],
                        reference_header=header,
                    ),
                    catalog,
                    purchase_references=purchase_references,
                )
                self.assertEqual(
                    self._import_values_for_code(result, "DA00091"),
                    ("织带参考供应商", "m", 0.4923),
                )

        with self.assertRaises(ProductImportConversionError):
            convert_bom(
                self._write_reference_bom(
                    self.root / "incomplete-reference-code.xlsx",
                    [["DA", "新织带", "1cm", "粉色", "m", 1, "DA"]],
                ),
                catalog,
                purchase_references=purchase_references,
            )

    def test_purchase_order_loader_is_not_touched_without_an_explicit_reference(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "reference-catalog.xlsx"))
        loader_calls = 0

        def unavailable_loader():
            nonlocal loader_calls
            loader_calls += 1
            raise AssertionError("没有明确采购参考时不应读取采购订单")

        result = convert_bom(
            self._write_reference_bom(
                self.root / "no-purchase-reference.xlsx",
                [["DA", "新织带", "1cm", "粉色", "m", 1, ""]],
            ),
            catalog,
            purchase_reference_loader=unavailable_loader,
        )

        self.assertEqual(loader_calls, 0)
        self.assertEqual(result.purchase_reference_fill_count, 0)
        self.assertEqual(self._import_values_for_code(result, "DA00091"), (None, None, None))

    def test_purchase_reference_uses_approved_positive_prices_and_converts_y_and_pcs(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "reference-catalog.xlsx"))
        purchase_references = read_purchase_order_references(
            self._write_purchase_orders(
                self.root / "purchase-orders.xlsx",
                [
                    ["2026-08-01", "PO-DA-001", "织带参考供应商", "已审核", "m", "DA00090", "已有织带", 1],
                    [None, None, None, None, "y", "DA0091", "参考织带-y", 0.45],
                    ["2026-09-01", "PO-DA-UNAPPROVED", "不得采用", "未审核", "y", "DA0091", "参考织带-y", 0.99],
                    ["2026-09-02", "PO-DA-NO-PRICE", "不得采用", "已审核", "y", "DA0091", "参考织带-y", None],
                    ["2026-09-03", "PO-DA-ZERO", "不得采用", "已审核", "y", "DA0091", "参考织带-y", 0],
                    ["2026-08-05", "PO-EB-001", "上海大马哈服饰有限公司", "已审核", "个", "EB0091", "参考拉头-个", 0.16],
                    ["2026-09-04", "PO-EB-UNAPPROVED", "不得采用", "未审核", "个", "EB0091", "参考拉头-个", 0.99],
                ],
            )
        )
        result = convert_bom(
            self._write_reference_bom(
                self.root / "reference-conversion.xlsx",
                [
                    ["DA", "新织带", "1cm", "粉色", "m", 1, "DA0091"],
                    ["EB", "新拉头", "5#", "黑色", "pcs", 1, "EB0091"],
                ],
            ),
            catalog,
            purchase_references=purchase_references,
        )

        # 1 y = 0.914 m, so 0.45/y becomes 0.4923/m after four-decimal rounding.
        self.assertEqual(
            self._import_values_for_code(result, "DA00091"),
            ("织带参考供应商", "m", 0.4923),
        )
        # The reference item explicitly says 1 个 = 1 pcs.
        self.assertEqual(
            self._import_values_for_code(result, "EB00091"),
            ("上海大马哈服饰有限公司", "pcs", 0.16),
        )

    def test_explicit_purchase_reference_overrides_a_builtin_rule(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "reference-catalog.xlsx"))
        purchase_references = read_purchase_order_references(
            self._write_purchase_orders(
                self.root / "purchase-orders.xlsx",
                [
                    ["2026-08-01", "PO-DA-001", "参考供应商", "已审核", "m", "DA00090", "已有织带", 1],
                    [None, None, None, None, "y", "DA0091", "参考织带-y", 0.45],
                ],
            )
        )
        result = convert_bom(
            self._write_reference_bom(
                self.root / "explicit-reference-wins.xlsx",
                [["A", "300D细纹/PVC-粉色", "门幅147cm", "粉色", "m", 1, "DA0091"]],
            ),
            catalog,
            purchase_references=purchase_references,
        )

        self.assertEqual(
            self._import_values_for_code(result, "A00002"),
            ("参考供应商", "m", 0.4923),
        )

    def test_purchase_reference_accepts_repeated_dimension_unit_spelling(self) -> None:
        catalog_path = self._write_reference_catalog(self.root / "dimension-catalog.xlsx")
        workbook = load_workbook(catalog_path)
        try:
            sheet = workbook["sheet1（名称勿改）"]
            sheet.cell(7, 4, "72.5*40mm")
            workbook.save(catalog_path)
        finally:
            workbook.close()
        catalog = read_product_catalog(catalog_path)
        purchase_references = read_purchase_order_references(
            self._write_purchase_orders(
                self.root / "dimension-orders.xlsx",
                [["2026-09-01", "PO-DIM-001", "尺寸参考供应商", "已审核", "m", "DA0092", "参考织带-m", 0.5]],
            )
        )
        result = convert_bom(
            self._write_reference_bom(
                self.root / "dimension-bom.xlsx",
                [["DA", "新织带", "72.5mm*40mm", "", "m", 1, "DA0092"]],
            ),
            catalog,
            purchase_references=purchase_references,
        )
        self.assertEqual(
            self._import_values_for_code(result, "DA00091"),
            ("尺寸参考供应商", "m", 0.5),
        )

    def test_one_over_n_packaging_uses_two_units_without_supplier_or_price(self) -> None:
        catalog = read_product_catalog(
            self._write_catalog(
                self.root / "packaging-catalog.xlsx",
                [
                    ["", "G00430", "已有展示盒", "包材（G）", "", "pcs", ""],
                    ["", "K00115", "已有外箱", "外箱（K)", "", "pcs", ""],
                ],
            )
        )
        result = convert_bom(
            self._write_reference_bom(
                self.root / "packaging-bom.xlsx",
                [
                    ["G", "展示盒1/5", "32*24*36cm", "新展示盒", "pcs", 1, ""],
                    ["K", "外箱1/5", "33.5*25.5*37cm", "新外箱", "pcs", 1, ""],
                ],
            ),
            catalog,
        )
        self.assertEqual(result.line_multi_unit_count, 2)
        imported = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            sheet = imported["sheet1（名称勿改）"]
            for code in ("G00431", "K00116"):
                row = self._row_for_code(sheet, code)
                self.assertEqual(
                    [
                        sheet.cell(row, self._template_column(sheet, field)).value
                        for field in (
                            "baseunitid.name",
                            "ismulti_unit",
                            "fixunit1.name",
                            "coefficient1",
                            "conversionunitid1.name",
                            "purchaseunitid.name",
                            "saleunitid.name",
                            "storeunitid.name",
                        )
                    ],
                    ["pcs", "是", "个", 5, "pcs", "个", "个", "个"],
                )
                self.assertIsNone(
                    sheet.cell(row, self._template_column(sheet, "venderid.name")).value
                )
                self.assertIsNone(
                    sheet.cell(row, self._template_column(sheet, "price_purchaseprice")).value
                )
                self.assertEqual(
                    [
                        sheet.cell(row + offset, self._template_column(sheet, "barcode_unitid.name")).value
                        for offset in (0, 1)
                    ],
                    ["pcs", "个"],
                )
        finally:
            imported.close()

    def test_purchase_reference_keeps_mixed_dimension_units_and_separators_distinct(self) -> None:
        for old_spec, new_spec in (("72.5cm*40cm", "72.5mm*40cm"), ("12mm", "1,2mm")):
            with self.subTest(old_spec=old_spec, new_spec=new_spec):
                catalog_path = self._write_reference_catalog(self.root / "strict-dimension-catalog.xlsx")
                workbook = load_workbook(catalog_path)
                workbook.active.cell(7, 4, old_spec)
                workbook.save(catalog_path)
                workbook.close()
                references = read_purchase_order_references(self._write_purchase_orders(
                    self.root / "strict-dimension-orders.xlsx",
                    [["2026-09-01", "PO-DIM", "参考供应商", "已审核", "m", "DA0092", "参考织带", 0.5]],
                ))
                with self.assertRaisesRegex(ProductImportConversionError, "规格.*不一致"):
                    convert_bom(self._write_reference_bom(self.root / "strict-dimension-bom.xlsx", [
                        ["DA", "新织带", new_spec, "", "m", 1, "DA0092"],
                    ]), read_product_catalog(catalog_path), purchase_references=references)

    def test_packaging_rejects_invalid_count_ratios_and_non_count_units(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "invalid-packaging-catalog.xlsx"))
        for name, unit in (("展示盒1/0", "pcs"), ("展示盒1/2.5", "pcs"), ("外箱1/-5", "pcs"), ("展示盒1/5", "kg")):
            with self.subTest(name=name, unit=unit):
                with self.assertRaises(ProductImportConversionError):
                    convert_bom(self._write_reference_bom(self.root / "invalid-packaging-bom.xlsx", [
                        ["G", name, "32*24*36cm", "", unit, 1, ""],
                    ]), catalog)

    def test_packaging_reference_uses_explicit_count_ratio_and_auxiliary_barcode(self) -> None:
        catalog_path = self._write_reference_catalog(self.root / "packaging-reference-catalog.xlsx")
        workbook = load_workbook(catalog_path)
        workbook.active.append(["G00430", "已有展示盒1/5", "包材（G）", "32*24*36cm", "pcs", "是", "个", 5, "pcs", ""])
        workbook.save(catalog_path)
        workbook.close()
        references = read_purchase_order_references(self._write_purchase_orders(
            self.root / "packaging-reference-orders.xlsx",
            [["2026-09-01", "PO-PACK", "包装参考供应商", "已审核", "pcs", "G00430", "已有展示盒1/5", 0.4]],
        ))
        result = convert_bom(self._write_reference_bom(self.root / "packaging-reference-bom.xlsx", [
            ["G", "展示盒1/5", "32*24*36cm", "新展示盒", "pcs", 1, "G00430"],
        ]), read_product_catalog(catalog_path), purchase_references=references)
        self.assertEqual(self._import_values_for_code(result, "G00431"), ("包装参考供应商", "个", 2))
        workbook = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            sheet = workbook.active
            row = self._row_for_code(sheet, "G00431")
            barcode = lambda offset: sheet.cell(row + offset, self._template_column(sheet, "barcode_barcode")).value
            self.assertNotEqual(barcode(0), barcode(1))
            self.assertEqual(sheet.cell(row, self._template_column(sheet, "price_barcode")).value, barcode(1))
        finally:
            workbook.close()

        for coefficient in (None, 3):
            with self.subTest(reference_coefficient=coefficient):
                workbook = load_workbook(catalog_path)
                workbook.active.cell(workbook.active.max_row, 8).value = coefficient
                workbook.save(catalog_path)
                workbook.close()
                with self.assertRaisesRegex(ProductImportConversionError, "没有可用于 个"):
                    convert_bom(self._write_reference_bom(self.root / "invalid-packaging-reference-bom.xlsx", [
                        ["G", "展示盒1/5", "32*24*36cm", "新展示盒", "pcs", 1, "G00430"],
                    ]), read_product_catalog(catalog_path), purchase_references=references)

    def test_explicit_reference_updates_all_prices_for_the_new_supplier(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "mesh-reference-catalog.xlsx"))
        references = read_purchase_order_references(self._write_purchase_orders(
            self.root / "mesh-reference-orders.xlsx",
            [["2026-09-01", "PO-MESH", "新参考供应商", "已审核", "m", "DA0092", "参考材料", 10]],
        ))
        result = convert_bom(self._write_reference_bom(self.root / "mesh-reference-bom.xlsx", [
            ["A", "三明治网", "", "", "m", 1, "DA0092"],
        ]), catalog, purchase_references=references)
        workbook = load_workbook(io.BytesIO(result.import_template_bytes), data_only=True)
        try:
            sheet = workbook.active
            row = self._row_for_code(sheet, "A00002")
            self.assertEqual(sheet.cell(row, self._template_column(sheet, "venderid.name")).value, "新参考供应商")
            self.assertEqual([
                (sheet.cell(row + offset, self._template_column(sheet, "price_unitid.name")).value,
                 sheet.cell(row + offset, self._template_column(sheet, "price_purchaseprice")).value)
                for offset in (0, 1)
            ], [("m", 10), ("y", 9.14)])
        finally:
            workbook.close()

    def test_purchase_reference_rejects_same_day_conflict_missing_reference_and_unconvertible_unit(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "reference-catalog.xlsx"))

        same_day_conflict = self._write_purchase_orders(
            self.root / "same-day-conflict.xlsx",
            [
                ["2026-08-01", "PO-DA-001", "供应商甲", "已审核", "m", "DA0092", "参考织带-m", 0.45],
                ["2026-08-01", "PO-DA-002", "供应商乙", "已审核", "m", "DA0092", "参考织带-m", 0.46],
            ],
        )
        conflicting_references = read_purchase_order_references(same_day_conflict)
        with self.assertRaises(ProductImportConversionError):
            convert_bom(
                self._write_reference_bom(
                    self.root / "same-day-conflict-bom.xlsx",
                    [["DA", "新织带", "1cm", "粉色", "m", 1, "DA0092"]],
                ),
                catalog,
                purchase_references=conflicting_references,
            )

        purchase_references = read_purchase_order_references(
            self._write_purchase_orders(
                self.root / "valid-purchase-orders.xlsx",
                [
                    ["2026-08-01", "PO-DA-001", "织带参考供应商", "已审核", "m", "DA00090", "已有织带", 1],
                    [None, None, None, None, "y", "DA0091", "参考织带-y", 0.45],
                ],
            )
        )
        with self.subTest(case="reference_not_found"):
            with self.assertRaises(ProductImportConversionError):
                convert_bom(
                    self._write_reference_bom(
                        self.root / "unknown-reference.xlsx",
                        [["DA", "新织带", "1cm", "粉色", "m", 1, "DA9999"]],
                    ),
                    catalog,
                    purchase_references=purchase_references,
                )
        with self.subTest(case="unit_cannot_convert"):
            with self.assertRaises(ProductImportConversionError):
                convert_bom(
                    self._write_reference_bom(
                        self.root / "unconvertible-reference-unit.xlsx",
                        [["DA", "新织带", "1cm", "粉色", "pcs", 1, "DA0091"]],
                    ),
                    catalog,
                    purchase_references=purchase_references,
                )

    def test_purchase_reference_rejects_conflicting_references_for_one_new_material(self) -> None:
        catalog = read_product_catalog(self._write_reference_catalog(self.root / "reference-catalog.xlsx"))
        purchase_references = read_purchase_order_references(
            self._write_purchase_orders(
                self.root / "purchase-orders.xlsx",
                [
                    ["2026-08-01", "PO-DA-001", "供应商甲", "已审核", "m", "DA0091", "参考织带-y", 0.45],
                    ["2026-08-02", "PO-DA-002", "供应商乙", "已审核", "m", "DA0092", "参考织带-m", 0.50],
                ],
            )
        )
        with self.assertRaises(ProductImportConversionError):
            convert_bom(
                self._write_reference_bom(
                    self.root / "conflicting-bom-references.xlsx",
                    [
                        ["DA", "同一新织带", "1cm", "粉色", "m", 1, "DA0091"],
                        ["DA", "同一新织带", "1cm", "粉色", "m", 2, "DA0092"],
                    ],
                    reference_header="对应材料",
                ),
                catalog,
                purchase_references=purchase_references,
            )

    def test_purchase_order_store_replaces_independently_without_touching_product_catalog(self) -> None:
        state_dir = self.root / "runtime"
        catalog_path = self._write_reference_catalog(self.root / "reference-catalog.xlsx")
        catalog_status = replace_current_catalog(state_dir, catalog_path, "reference-catalog.xlsx")
        first_purchase_path = self._write_purchase_orders(
            self.root / "first-purchase-orders.xlsx",
            [["2026-08-01", "PO-DA-001", "第一供应商", "已审核", "m", "DA0092", "参考织带-m", 0.40]],
        )
        first_status = replace_current_purchase_orders(state_dir, first_purchase_path, "first-purchase-orders.xlsx")
        self.assertIsNone(first_status.record_count_delta)
        self.assertIsNone(first_status.reference_count_delta)
        self.assertEqual(len(first_status.history), 1)
        self.assertTrue(current_catalog_path(state_dir).is_file())
        self.assertTrue(current_purchase_order_path(state_dir).is_file())
        self.assertEqual(current_catalog_status(state_dir).source_name, catalog_status.source_name)
        self.assertEqual(current_purchase_order_status(state_dir).source_name, first_status.source_name)

        second_purchase_path = self._write_purchase_orders(
            self.root / "second-purchase-orders.xlsx",
            [
                ["2026-08-02", "PO-DA-002", "第二供应商", "已审核", "m", "DA0092", "参考织带-m", 0.50],
                ["2026-08-02", "PO-EB-002", "拉头供应商", "已审核", "个", "EB0091", "参考拉头-个", 0.16],
            ],
        )
        second_status = replace_current_purchase_orders(state_dir, second_purchase_path, "second-purchase-orders.xlsx")
        self.assertEqual(current_catalog_status(state_dir).source_name, "reference-catalog.xlsx")
        reloaded_purchase_status = current_purchase_order_status(state_dir)
        self.assertEqual(reloaded_purchase_status.source_name, second_status.source_name)
        self.assertEqual(second_status.record_count_delta, 1)
        self.assertEqual(second_status.reference_count_delta, 1)
        self.assertEqual(len(reloaded_purchase_status.history), 2)
        self.assertEqual(reloaded_purchase_status.history[-1].source_name, "second-purchase-orders.xlsx")
        self.assertEqual(len(current_catalog_status(state_dir).history), 1)
        self.assertEqual(list(state_dir.glob("*.bak")), [])
        self.assertEqual(list(state_dir.glob(".incoming-*")), [])

        result = convert_bom(
            self._write_reference_bom(
                self.root / "use-replaced-purchase-orders.xlsx",
                [["DA", "新织带", "1cm", "粉色", "m", 1, "DA0092"]],
            ),
            load_current_catalog(state_dir),
            purchase_references=load_current_purchase_order_references(state_dir),
        )
        self.assertEqual(
            self._import_values_for_code(result, "DA00091"),
            ("第二供应商", "m", 0.5),
        )

    def test_catalog_update_replaces_excel_and_keeps_count_history(self) -> None:
        state_dir = self.root / "runtime"
        first = self._write_catalog(self.root / "first.xlsx")
        status = replace_current_catalog(state_dir, first, "first.xlsx")
        self.assertEqual(status.item_count, 7)
        self.assertIsNone(status.item_count_delta)
        self.assertEqual(len(status.history), 1)
        self.assertTrue(current_catalog_path(state_dir).is_file())

        second = self._write_catalog(
            self.root / "second.xlsx",
            [["", "DA00024", "新的当前商品", "织带（DA）", "", "m", ""]],
        )
        status = replace_current_catalog(state_dir, second, "second.xlsx")
        self.assertEqual(status.source_name, "second.xlsx")
        self.assertEqual(status.item_count_delta, -6)
        self.assertEqual([entry.source_name for entry in status.history], ["first.xlsx", "second.xlsx"])
        self.assertEqual(load_current_catalog(state_dir).item_count, 1)
        reloaded_status = current_catalog_status(state_dir)
        self.assertEqual(reloaded_status.source_name, "second.xlsx")
        self.assertEqual(reloaded_status.history[-1].item_count_delta, -6)
        self.assertEqual(list(state_dir.glob("*.bak")), [])
        self.assertEqual([path.name for path in state_dir.glob("*.xlsx")], ["current_product_list.xlsx"])
        self.assertEqual([path.name for path in state_dir.glob("*.json")], ["current_product_list.json"])

        metadata = json.loads((state_dir / "current_product_list.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["schema_version"], 2)
        self.assertEqual(len(metadata["history"]), 2)

    def test_legacy_metadata_becomes_baseline_before_the_next_update(self) -> None:
        state_dir = self.root / "runtime"
        first_catalog = self._write_catalog(self.root / "legacy-catalog.xlsx")
        replace_current_catalog(state_dir, first_catalog, "legacy-catalog.xlsx")
        (state_dir / "current_product_list.json").write_text(
            json.dumps(
                {
                    "source_name": "legacy-catalog.xlsx",
                    "updated_at": "2026-09-03 15:42",
                    "item_count": 999,
                    "history": "旧版本没有可用历史",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        catalog_baseline = current_catalog_status(state_dir)
        self.assertEqual(catalog_baseline.item_count, 7)
        self.assertEqual(len(catalog_baseline.history), 1)
        self.assertIsNone(catalog_baseline.history[0].item_count_delta)

        next_catalog = self._write_catalog(
            self.root / "next-catalog.xlsx",
            [["", "DA00024", "新的当前商品", "织带（DA）", "", "m", ""]],
        )
        catalog_status = replace_current_catalog(state_dir, next_catalog, "next-catalog.xlsx")
        self.assertEqual([entry.item_count for entry in catalog_status.history], [7, 1])
        self.assertEqual(catalog_status.history[-1].item_count_delta, -6)

        first_purchase_orders = self._write_purchase_orders(
            self.root / "legacy-purchase-orders.xlsx",
            [["2026-08-01", "PO-DA-001", "第一供应商", "已审核", "m", "DA0092", "参考织带-m", 0.40]],
        )
        replace_current_purchase_orders(state_dir, first_purchase_orders, "legacy-purchase-orders.xlsx")
        (state_dir / "current_purchase_orders.json").write_text(
            json.dumps(
                {
                    "source_name": "legacy-purchase-orders.xlsx",
                    "updated_at": "2026-09-03 15:42",
                    "record_count": 1,
                    "reference_count": 1,
                    "latest_document_date": "2026-08-01",
                    "history": "旧版本没有可用历史",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        purchase_baseline = current_purchase_order_status(state_dir)
        self.assertEqual(len(purchase_baseline.history), 1)
        self.assertIsNone(purchase_baseline.history[0].record_count_delta)
        self.assertIsNone(purchase_baseline.history[0].reference_count_delta)

        next_purchase_orders = self._write_purchase_orders(
            self.root / "next-purchase-orders.xlsx",
            [
                ["2026-08-02", "PO-DA-002", "第二供应商", "已审核", "m", "DA0092", "参考织带-m", 0.50],
                ["2026-08-02", "PO-EB-002", "拉头供应商", "已审核", "个", "EB0091", "参考拉头-个", 0.16],
            ],
        )
        purchase_status = replace_current_purchase_orders(
            state_dir,
            next_purchase_orders,
            "next-purchase-orders.xlsx",
        )
        self.assertEqual(len(purchase_status.history), 2)
        self.assertEqual(purchase_status.record_count_delta, 1)
        self.assertEqual(purchase_status.reference_count_delta, 1)

    def test_invalid_catalog_does_not_change_current_file_or_history(self) -> None:
        state_dir = self.root / "runtime"
        catalog_path = self._write_catalog(self.root / "valid-catalog.xlsx")
        replace_current_catalog(state_dir, catalog_path, "valid-catalog.xlsx")
        workbook_before = current_catalog_path(state_dir).read_bytes()
        metadata_path = state_dir / "current_product_list.json"
        metadata_before = metadata_path.read_bytes()
        invalid_path = self.root / "invalid-catalog.xlsx"
        invalid_path.write_bytes(b"not an xlsx workbook")

        with self.assertRaises(Exception):
            replace_current_catalog(state_dir, invalid_path, "invalid-catalog.xlsx")

        self.assertEqual(current_catalog_path(state_dir).read_bytes(), workbook_before)
        self.assertEqual(metadata_path.read_bytes(), metadata_before)
        self.assertEqual(len(current_catalog_status(state_dir).history), 1)

    def test_interrupted_catalog_update_is_forward_recovered_without_duplicate_history(self) -> None:
        state_dir = self.root / "runtime"
        replace_current_catalog(
            state_dir,
            self._write_catalog(self.root / "baseline.xlsx"),
            "baseline.xlsx",
        )
        next_catalog = self._write_catalog(
            self.root / "next.xlsx",
            [["", "A00001", "更新后商品", "面料（A)", "", "m", ""]],
        )

        real_finish = product_import_store._finish_prepared_update_unlocked
        finish_calls = 0

        def interrupt_after_prepare(runtime_dir):
            nonlocal finish_calls
            finish_calls += 1
            if finish_calls == 2:
                raise RuntimeError("simulated process interruption")
            return real_finish(runtime_dir)

        with mock.patch.object(
            product_import_store,
            "_finish_prepared_update_unlocked",
            side_effect=interrupt_after_prepare,
        ):
            with self.assertRaises(RuntimeError):
                replace_current_catalog(state_dir, next_catalog, "next.xlsx")

        self.assertTrue((state_dir / ".source-update.pending.json").is_file())
        self.assertEqual(len(list(state_dir.glob(".incoming-*.xlsx"))), 1)
        recovered = current_catalog_status(state_dir)
        self.assertEqual(recovered.source_name, "next.xlsx")
        self.assertEqual([entry.source_name for entry in recovered.history], ["baseline.xlsx", "next.xlsx"])
        self.assertFalse((state_dir / ".source-update.pending.json").exists())
        self.assertEqual(list(state_dir.glob(".incoming-*.xlsx")), [])
        self.assertEqual(len(current_catalog_status(state_dir).history), 2)

    def test_catalog_metadata_write_failure_recovers_after_data_switch(self) -> None:
        state_dir = self.root / "runtime"
        replace_current_catalog(
            state_dir,
            self._write_catalog(self.root / "baseline.xlsx"),
            "baseline.xlsx",
        )
        next_catalog = self._write_catalog(
            self.root / "next.xlsx",
            [["", "A00001", "更新后商品", "面料（A)", "", "m", ""]],
        )
        real_replace = os.replace

        def fail_metadata_replace(source, destination):
            if Path(destination).name == "current_product_list.json":
                raise OSError("simulated metadata replace failure")
            return real_replace(source, destination)

        with mock.patch.object(product_import_store.os, "replace", side_effect=fail_metadata_replace):
            with self.assertRaises(OSError):
                replace_current_catalog(state_dir, next_catalog, "next.xlsx")

        self.assertEqual(read_product_catalog(current_catalog_path(state_dir)).item_count, 1)
        self.assertTrue((state_dir / ".source-update.pending.json").is_file())
        recovered = current_catalog_status(state_dir)
        self.assertEqual(recovered.source_name, "next.xlsx")
        self.assertEqual(recovered.item_count, 1)
        self.assertEqual(len(recovered.history), 2)
        self.assertFalse((state_dir / ".source-update.pending.json").exists())

    def test_prepared_update_persists_staged_workbook_before_journal(self) -> None:
        state_dir = self.root / "runtime"
        state_dir.mkdir()
        staged = state_dir / ".incoming-catalog-test.xlsx"
        staged.write_bytes(b"staged workbook")
        events: list[tuple[str, str]] = []

        with (
            mock.patch.object(
                product_import_store,
                "_fsync_file",
                side_effect=lambda path: events.append(("file", path.name)),
            ),
            mock.patch.object(
                product_import_store,
                "_fsync_directory",
                side_effect=lambda path: events.append(("directory", path.name)),
            ),
            mock.patch.object(
                product_import_store,
                "_atomic_write_bytes",
                side_effect=lambda path, _content: events.append(("journal", path.name)),
            ),
        ):
            product_import_store._prepare_pending_update_unlocked(
                state_dir,
                kind="catalog",
                staged_data=staged,
                metadata_payload={"schema_version": 2, "source_name": "next.xlsx"},
            )

        self.assertEqual(
            events,
            [
                ("file", ".incoming-catalog-test.xlsx"),
                ("directory", "runtime"),
                ("journal", ".source-update.pending.json"),
            ],
        )

    def test_visible_journal_is_confirmed_durable_before_current_file_switches(self) -> None:
        state_dir = self.root / "runtime"
        replace_current_catalog(
            state_dir,
            self._write_catalog(self.root / "baseline.xlsx"),
            "baseline.xlsx",
        )
        next_catalog = self._write_catalog(
            self.root / "next.xlsx",
            [["", "A00001", "更新后商品", "面料（A)", "", "m", ""]],
        )
        real_fsync_directory = product_import_store._fsync_directory
        fsync_calls = 0

        def fail_journal_directory_fsync_once(path):
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 2:
                raise OSError("simulated journal directory fsync failure")
            return real_fsync_directory(path)

        with mock.patch.object(
            product_import_store,
            "_fsync_directory",
            side_effect=fail_journal_directory_fsync_once,
        ):
            status = replace_current_catalog(state_dir, next_catalog, "next.xlsx")

        self.assertGreaterEqual(fsync_calls, 3)
        self.assertEqual(status.source_name, "next.xlsx")
        self.assertEqual(read_product_catalog(current_catalog_path(state_dir)).item_count, 1)
        self.assertFalse((state_dir / ".source-update.pending.json").exists())

    def test_unconfirmed_journal_never_switches_current_catalog(self) -> None:
        state_dir = self.root / "runtime"
        replace_current_catalog(
            state_dir,
            self._write_catalog(self.root / "baseline.xlsx"),
            "baseline.xlsx",
        )
        data_before = current_catalog_path(state_dir).read_bytes()
        metadata_path = state_dir / "current_product_list.json"
        metadata_before = metadata_path.read_bytes()
        next_catalog = self._write_catalog(
            self.root / "next.xlsx",
            [["", "A00001", "更新后商品", "面料（A)", "", "m", ""]],
        )
        real_fsync_directory = product_import_store._fsync_directory
        fsync_calls = 0

        def fail_journal_directory_fsync_persistently(path):
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls >= 2:
                raise OSError("simulated persistent directory fsync failure")
            return real_fsync_directory(path)

        with mock.patch.object(
            product_import_store,
            "_fsync_directory",
            side_effect=fail_journal_directory_fsync_persistently,
        ):
            with self.assertRaises(OSError):
                replace_current_catalog(state_dir, next_catalog, "next.xlsx")

        self.assertEqual(fsync_calls, 3)
        self.assertEqual(current_catalog_path(state_dir).read_bytes(), data_before)
        self.assertEqual(metadata_path.read_bytes(), metadata_before)
        self.assertTrue((state_dir / ".source-update.pending.json").is_file())
        self.assertEqual(len(list(state_dir.glob(".incoming-catalog-*.xlsx"))), 1)

        real_fsync_file = product_import_store._fsync_file

        def fail_pending_recovery_barrier(path):
            if path.name == ".source-update.pending.json":
                raise OSError("simulated recovery journal fsync failure")
            return real_fsync_file(path)

        with mock.patch.object(
            product_import_store,
            "_fsync_file",
            side_effect=fail_pending_recovery_barrier,
        ):
            with self.assertRaises(OSError):
                current_catalog_status(state_dir)

        self.assertEqual(current_catalog_path(state_dir).read_bytes(), data_before)
        self.assertEqual(metadata_path.read_bytes(), metadata_before)
        self.assertTrue((state_dir / ".source-update.pending.json").is_file())
        self.assertEqual(len(list(state_dir.glob(".incoming-catalog-*.xlsx"))), 1)

        recovered = current_catalog_status(state_dir)
        self.assertEqual(recovered.source_name, "next.xlsx")
        self.assertEqual(recovered.item_count, 1)
        self.assertEqual(len(recovered.history), 2)
        self.assertFalse((state_dir / ".source-update.pending.json").exists())
        self.assertEqual(list(state_dir.glob(".incoming-*.xlsx")), [])

    def test_abandoned_update_files_are_cleaned_before_a_read(self) -> None:
        state_dir = self.root / "runtime"
        replace_current_catalog(
            state_dir,
            self._write_catalog(self.root / "baseline.xlsx"),
            "baseline.xlsx",
        )
        orphan_names = (
            ".incoming-catalog-abandoned.xlsx",
            ".incoming-purchase-orders-abandoned.xlsx",
            ".atomic-.source-update.pending.json-abandoned",
            ".atomic-current_product_list.json-abandoned",
            ".atomic-current_purchase_orders.json-abandoned",
        )
        for name in orphan_names:
            (state_dir / name).write_bytes(b"abandoned")

        status = current_catalog_status(state_dir)

        self.assertEqual(status.source_name, "baseline.xlsx")
        self.assertEqual(status.item_count, 7)
        self.assertEqual([path.name for path in state_dir.glob(".incoming-*")], [])
        self.assertEqual([path.name for path in state_dir.glob(".atomic-*")], [])
        self.assertEqual(
            [path.name for path in state_dir.glob("*.xlsx")],
            ["current_product_list.xlsx"],
        )

    def test_purchase_order_metadata_write_failure_is_retried_and_committed(self) -> None:
        state_dir = self.root / "runtime"
        first = self._write_purchase_orders(
            self.root / "first-purchase.xlsx",
            [["2026-08-01", "PO-1", "第一供应商", "已审核", "m", "DA0092", "参考织带", 0.4]],
        )
        replace_current_purchase_orders(state_dir, first, "first-purchase.xlsx")
        second = self._write_purchase_orders(
            self.root / "second-purchase.xlsx",
            [
                ["2026-08-02", "PO-2", "第二供应商", "已审核", "m", "DA0092", "参考织带", 0.5],
                ["2026-08-02", "PO-3", "拉头供应商", "已审核", "pcs", "EB0091", "参考拉头", 0.16],
            ],
        )
        real_replace = os.replace
        failure_count = 0

        def fail_metadata_replace_once(source, destination):
            nonlocal failure_count
            if Path(destination).name == "current_purchase_orders.json" and failure_count == 0:
                failure_count += 1
                raise OSError("simulated transient metadata replace failure")
            return real_replace(source, destination)

        with mock.patch.object(product_import_store.os, "replace", side_effect=fail_metadata_replace_once):
            status = replace_current_purchase_orders(state_dir, second, "second-purchase.xlsx")

        self.assertEqual(failure_count, 1)
        self.assertEqual(status.record_count_delta, 1)
        self.assertEqual(status.reference_count_delta, 1)
        self.assertEqual(len(current_purchase_order_status(state_dir).history), 2)
        self.assertFalse((state_dir / ".source-update.pending.json").exists())

    def test_catalog_history_survives_an_unreadable_current_workbook(self) -> None:
        state_dir = self.root / "runtime"
        replace_current_catalog(
            state_dir,
            self._write_catalog(self.root / "first.xlsx"),
            "first.xlsx",
        )
        replace_current_catalog(
            state_dir,
            self._write_catalog(
                self.root / "second.xlsx",
                [["", "A00001", "第二版", "面料（A)", "", "m", ""]],
            ),
            "second.xlsx",
        )
        current_catalog_path(state_dir).write_bytes(b"unreadable workbook")

        status = replace_current_catalog(
            state_dir,
            self._write_catalog(
                self.root / "third.xlsx",
                [
                    ["", "A00001", "第三版一", "面料（A)", "", "m", ""],
                    ["", "A00002", "第三版二", "面料（A)", "", "m", ""],
                ],
            ),
            "third.xlsx",
        )

        self.assertEqual([entry.source_name for entry in status.history], ["first.xlsx", "second.xlsx", "third.xlsx"])
        self.assertIsNone(status.item_count_delta)
        self.assertEqual(status.item_count, 2)

    def test_invalid_purchase_orders_do_not_change_current_file_or_history(self) -> None:
        state_dir = self.root / "runtime"
        valid = self._write_purchase_orders(
            self.root / "valid-purchase.xlsx",
            [["2026-08-01", "PO-1", "第一供应商", "已审核", "m", "DA0092", "参考织带", 0.4]],
        )
        replace_current_purchase_orders(state_dir, valid, "valid-purchase.xlsx")
        workbook_before = current_purchase_order_path(state_dir).read_bytes()
        metadata_path = state_dir / "current_purchase_orders.json"
        metadata_before = metadata_path.read_bytes()
        invalid = self.root / "invalid-purchase.xlsx"
        invalid.write_bytes(b"not an xlsx workbook")

        with self.assertRaises(Exception):
            replace_current_purchase_orders(state_dir, invalid, "invalid-purchase.xlsx")

        self.assertEqual(current_purchase_order_path(state_dir).read_bytes(), workbook_before)
        self.assertEqual(metadata_path.read_bytes(), metadata_before)
        self.assertEqual(len(current_purchase_order_status(state_dir).history), 1)
        self.assertEqual([path.name for path in state_dir.glob("*.xlsx")], ["current_purchase_orders.xlsx"])
        self.assertEqual([path.name for path in state_dir.glob("*.json")], ["current_purchase_orders.json"])

    def test_concurrent_catalog_updates_do_not_drop_history_entries(self) -> None:
        state_dir = self.root / "runtime"
        baseline = self._write_catalog(self.root / "baseline.xlsx")
        replace_current_catalog(state_dir, baseline, "baseline.xlsx")
        one_item = self._write_catalog(
            self.root / "one-item.xlsx",
            [["", "A00001", "一条", "面料（A)", "", "m", ""]],
        )
        two_items = self._write_catalog(
            self.root / "two-items.xlsx",
            [
                ["", "A00001", "第一条", "面料（A)", "", "m", ""],
                ["", "A00002", "第二条", "面料（A)", "", "m", ""],
            ],
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(replace_current_catalog, state_dir, one_item, "one-item.xlsx"),
                pool.submit(replace_current_catalog, state_dir, two_items, "two-items.xlsx"),
            ]
            for future in futures:
                future.result()

        status = current_catalog_status(state_dir)
        self.assertEqual(len(status.history), 3)
        self.assertEqual(
            {entry.source_name for entry in status.history},
            {"baseline.xlsx", "one-item.xlsx", "two-items.xlsx"},
        )
        self.assertEqual(status.history[-1].source_name, status.source_name)
        for previous, current in zip(status.history, status.history[1:]):
            self.assertEqual(current.item_count_delta, current.item_count - previous.item_count)

    def test_source_upload_boxes_show_counts_and_histories_are_collapsed(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "templates" / "product_import_conversion.html"
        template = template_path.read_text(encoding="utf-8")

        catalog_input = template.index('name="catalog_file"')
        catalog_label_start = template.rindex('<label class="upload-surface">', 0, catalog_input)
        catalog_label_end = template.index("</label>", catalog_input)
        purchase_input = template.index('name="purchase_order_file"')
        purchase_label_start = template.rindex('<label class="upload-surface">', 0, purchase_input)
        purchase_label_end = template.index("</label>", purchase_input)

        self.assertIn("product_import_catalog.item_count", template[catalog_label_start:catalog_label_end])
        self.assertIn(
            "product_import_purchase_orders.record_count",
            template[purchase_label_start:purchase_label_end],
        )
        self.assertIn(
            "product_import_purchase_orders.reference_count",
            template[purchase_label_start:purchase_label_end],
        )
        for details_id in ("catalog-update-history", "purchase-order-update-history"):
            details_start = template.index(f'<details id="{details_id}"')
            opening_tag_end = template.index(">", details_start)
            self.assertNotIn(" open", template[details_start:opening_tag_end])
        self.assertIn("product_import_catalog.history|reverse", template)
        self.assertIn("product_import_purchase_orders.history|reverse", template)

    def test_step_two_rules_are_collapsed_while_bom_upload_stays_visible(self) -> None:
        template_path = Path(__file__).resolve().parents[1] / "templates" / "product_import_conversion.html"
        template = template_path.read_text(encoding="utf-8")

        details_start = template.index('<details id="conversion-rules" class="workflow-note-list usage-card-collapsible">')
        opening_tag_end = template.index(">", details_start)
        details_end = template.index("</details>", opening_tag_end)
        upload_form = template.index('<form class="tool-form" action="{{ tool.run_route }}"', details_end)

        self.assertNotIn(" open", template[details_start:opening_tag_end])
        self.assertIn("采购订单参考", template[opening_tag_end:details_end])
        self.assertLess(details_end, upload_form)
        self.assertIn('name="bom_file"', template[upload_form:])
        self.assertIn("生成两份结果", template[upload_form:])
        hero_start = template.index('<p class="hero-text">')
        hero_end = template.index("</p>", hero_start)
        self.assertIn("显式参考优先于内置默认规则", template[hero_start:hero_end])
        self.assertIn("显式参考优先于默认规则", template[upload_form:])
        self.assertNotIn("补空", template)
        from catalog.official_tools import TOOL_CATALOG
        usage = json.dumps(next(tool["usage"] for tool in TOOL_CATALOG if tool["id"] == "product_import_conversion"), ensure_ascii=False)
        self.assertNotIn("采购参考不会覆盖", usage)
        self.assertNotIn("补空", usage)
        self.assertIn("显式参考优先于内置默认规则", usage)
        self.assertIn("双方规格均非空", usage)
