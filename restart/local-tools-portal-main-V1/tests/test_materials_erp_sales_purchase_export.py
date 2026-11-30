"""Sales import compatibility for the 36-column purchase-plan export."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from portal_tools.materials_erp.sales_import import parse_sales_workbook
from portal_tools.materials_erp.sales_store import connect, import_orders


HEADERS = "合同日期 交货日期 销售合同 客户合同 客户简称 中文品名 产品编号 英文品名 合同数量 计量单位 合同备注 分配采购员 采购币种 采购单价 采购总价 厂商编号 厂商简称 产品条码 包装方式 特殊要求 内盒装量 外箱装量 箱数 计算箱数 外箱单位 总体积 外箱毛重 总毛重 外箱净重 总净重 外箱长度 外箱宽度 外箱高度 创建时间 修改时间 采购合同".split()


class PurchaseExportTests(unittest.TestCase):
    def row(self, **changes):
        return dict({"合同日期": "2026-10-01", "交货日期": "2026-12-01",
                     "销售合同": "TEST-SO-1", "客户合同": "000123", "客户简称": "测试客户",
                     "中文品名": "测试产品", "产品编号": "00123（包装附注）", "合同数量": 12,
                     "计量单位": "SETS", "合同备注": "备注", "厂商简称": "任意厂商",
                     "采购币种": "USD", "采购单价": 9.5, "采购总价": 114}, **changes)

    def parse(self, rows, headers=HEADERS, code="TEST-C1"):
        book = Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append([row.get(key) for key in headers])
        data = BytesIO()
        book.save(data)
        book.close()
        data.seek(0)
        with patch("portal_tools.materials_erp.sales_import._customer_code", return_value=code):
            return parse_sales_workbook(data)

    def test_new_export_reordered_columns_and_persisted_units(self):
        parsed = self.parse([self.row(), self.row(产品编号="00456", 计量单位="pcs")], list(reversed(HEADERS)))
        self.assertEqual(parsed["errors"], [])
        first = parsed["items"][0]
        self.assertEqual((first["product_code"], first["po_number"], first["unit"]), ("00123", "000123", "SETS"))
        self.assertEqual((first["currency"], first["tax_price"], first["tax_rate"]), ("人民币", "1", "0"))
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root) / "test.db"
            self.assertEqual(import_orders(db_path, parsed, mode="新增", actor_id=1)["imported"], ["TEST-SO-1"])
            with connect(db_path) as db:
                lines = db.execute("SELECT unit FROM sales_order_lines_v2 ORDER BY line_no").fetchall()
                self.assertEqual([line["unit"] for line in lines], ["SETS", "pcs"])

    def test_legacy_export_without_units_keeps_default(self):
        parsed = self.parse([self.row()], [key for key in HEADERS if key != "计量单位"])
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(parsed["items"][0]["unit"], "个")

    def test_blank_unit_blocks_entire_contract(self):
        parsed = self.parse([self.row(), self.row(计量单位="")])
        self.assertEqual(parsed["errors"][0]["reason"], "缺少：单位")
        with tempfile.TemporaryDirectory() as root:
            result = import_orders(Path(root) / "test.db", parsed, mode="新增", actor_id=1)
            self.assertEqual(result["imported"], [])

    def test_unknown_customer_is_actionable_and_explicit_code_is_supported(self):
        parsed = self.parse([self.row()], code="")
        self.assertEqual(parsed["items"], [])
        self.assertIn("客户简称“测试客户”尚未配置客户编码", parsed["errors"][0]["reason"])
        fixed = self.parse([self.row(客户编号="C-NEW")], HEADERS + ["客户编号"], code="")
        self.assertEqual(fixed["errors"], [])
        self.assertEqual(fixed["items"][0]["customer_code"], "C-NEW")

    def test_full_plan_keeps_zero_quantity_and_all_customers_and_vendors(self):
        parsed = self.parse([
            self.row(),
            self.row(产品编号="00456", 合同数量=0),
            self.row(销售合同="TEST-SO-KH", 客户简称="KMART 076（KH）",
                     厂商简称="其他厂商", 合同数量=0),
        ])
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(parsed["excluded"], {"数量为零": 0})
        self.assertEqual([line["source_row"] for line in parsed["items"]], [2, 3, 4])
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root) / "test.db"
            result = import_orders(db_path, parsed, mode="新增", actor_id=1)
            self.assertEqual(result["failures"], [])
            self.assertEqual(result["imported"], ["TEST-SO-1", "TEST-SO-KH"])
            with connect(db_path) as db:
                rows = db.execute("""SELECT o.order_no, o.customer_name, o.status,
                                      l.product_code, l.quantity
                                      FROM sales_order_lines_v2 l
                                      JOIN sales_orders_v2 o ON o.id=l.order_id
                                      ORDER BY o.id,l.line_no""").fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    ("TEST-SO-1", "测试客户", "未审核", "00123", "12"),
                    ("TEST-SO-1", "测试客户", "未审核", "00456", "0"),
                    ("TEST-SO-KH", "KMART 076（KH）", "未审核", "00123", "0"),
                ])

    def test_additional_customer_codes_preserve_legacy_codes(self):
        from portal_tools.materials_erp.sales_import import _customer_code
        from portal_tools.materials_erp.customer_codes import PURCHASE_PLAN_CUSTOMERS
        self.assertEqual(len(set(PURCHASE_PLAN_CUSTOMERS.values())), 6)
        for name, code in PURCHASE_PLAN_CUSTOMERS.items():
            self.assertEqual(_customer_code(name), code)
        self.assertEqual(_customer_code('KMART 076'), 'CST045')
        self.assertEqual(_customer_code('TARGET 040'), 'CST036')
        self.assertEqual(_customer_code('未登记客户'), '')

    def test_new_fields_migrate_without_changing_existing_orders(self):
        from portal_tools.materials_erp.sales_store import initialize
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'test.db'
            import_orders(path, self.parse([self.row()]), mode='新增', actor_id=1)
            with connect(path) as db:
                before = tuple(db.execute('SELECT id,quantity,tax_price FROM sales_order_lines_v2').fetchone())
                for column in ('purchaser',):
                    db.execute('ALTER TABLE sales_order_lines_v2 DROP COLUMN ' + column)
            initialize(path)
            initialize(path)
            with connect(path) as db:
                self.assertEqual(tuple(db.execute('SELECT id,quantity,tax_price FROM sales_order_lines_v2').fetchone()), before)
                self.assertEqual(tuple(db.execute('SELECT purchaser FROM sales_order_lines_v2').fetchone()), ('',))

    def test_purchasers_are_per_line_searchable_and_replaced_on_reimport(self):
        from portal_tools.materials_erp.sales_query import filters_from, list_sales
        parsed = self.parse([self.row(分配采购员='采购甲'), self.row(产品编号='00456', 分配采购员='采购乙')])
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'test.db'
            self.assertEqual(import_orders(path, parsed, mode='新增', actor_id=1)['failures'], [])
            with connect(path) as db:
                listing = list_sales(db, filters_from({'q': '采购乙'}))
                self.assertEqual(listing['order_count'], 1)
                self.assertEqual([row['purchaser'] for row in listing['rows']], ['采购甲', '采购乙'])
            parsed['items'][0]['purchaser'] = '采购丙'
            self.assertEqual(import_orders(path, parsed, mode='覆盖新增', actor_id=1)['failures'], [])
            with connect(path) as db:
                self.assertEqual([row[0] for row in db.execute('SELECT purchaser FROM sales_order_lines_v2 ORDER BY line_no')], ['采购丙', '采购乙'])


if __name__ == "__main__":
    unittest.main()
