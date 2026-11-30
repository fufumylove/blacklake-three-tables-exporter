import tempfile
import unittest
from pathlib import Path
from io import BytesIO

from openpyxl import Workbook
from flask import Flask

from portal_tools.materials_erp.sales_import import parse_sales_workbook
from portal_tools.materials_erp.sales_store import connect, import_orders, update_order_details, set_order_approval
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class SalesImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "sales.db"

    def workbook(self, rows):
        book = Workbook()
        ws = book.active
        ws.append(["销售合同", "合同日期", "客户编号", "客户简称", "客户合同", "产品编号", "合同数量", "厂商简称", "交货日期", "中文品名", "合同备注"])
        for row in rows:
            ws.append(row)
        path = self.root / "purchase.xlsx"
        book.save(path)
        return parse_sales_workbook(path)

    def test_all_vendors_and_contract_atomic_replacement(self):
        row = ["SO-1", "2026-10-01", "C1", "客户", "PO1", "001", 2, "其他厂商", "2026-11-01", "产品1", ""]
        parsed = self.workbook([row, row[:5] + ["002", 3] + row[7:]])
        self.assertEqual(len(parsed["items"]), 2)
        self.assertEqual(import_orders(self.db, parsed, mode="新增", actor_id=1)["imported"], ["SO-1"])
        self.assertEqual(len(import_orders(self.db, parsed, mode="新增", actor_id=1)["failures"]), 1)
        replacement = self.workbook([row])
        self.assertEqual(import_orders(self.db, replacement, mode="覆盖新增", actor_id=1)["imported"], ["SO-1"])
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sales_order_lines_v2").fetchone()[0], 1)
            db.execute("UPDATE sales_orders_v2 SET status='已审核'")
        result = import_orders(self.db, parsed, mode="覆盖新增", actor_id=1)
        self.assertIn("已审核", result["failures"][0]["reason"])
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sales_order_lines_v2").fetchone()[0], 1)

    def test_bad_row_blocks_whole_contract(self):
        row = ["SO-2", "2026-10-01", "C1", "客户", "PO1", "001", 2, "厂商", "2026-11-01", "产品", ""]
        parsed = self.workbook([row, row[:6] + ["bad"] + row[7:]])
        self.assertEqual(len(parsed["errors"]), 1)
        result = import_orders(self.db, parsed, mode="新增", actor_id=1)
        self.assertEqual(result["imported"], [])
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sales_orders_v2").fetchone()[0], 0)

    def test_import_rejects_quantities_that_cannot_be_used_in_inventory(self):
        row = ['SO-BAD', '2026-10-01', 'C1', '客户', 'PO1', '001', '0.0000001', '厂商', '2026-11-01', '产品', '']
        parsed = self.workbook([row])
        self.assertEqual(len(parsed['items']), 0)
        self.assertIn('数量无效', parsed['errors'][0]['reason'])

    def test_draft_order_edit_keeps_ids_and_checks_state(self):
        row = ['SO-EDIT', '2026-10-01', 'C1', '客户', 'PO1', '001', 2, '厂商', '2026-11-01', '产品', '']
        import_orders(self.db, self.workbook([row]), mode='新增', actor_id=1)
        with connect(self.db) as db:
            order_id = db.execute('SELECT id FROM sales_orders_v2').fetchone()[0]
            line_id = db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        header = {'order_on': '2026-10-02', 'customer_code': 'C1', 'customer_name': '客户', 'currency': 'USD'}
        line = {'id': str(line_id), 'product_code': '001', 'product_name': '产品', 'unit': '个', 'quantity': '5', 'tax_price': '2', 'tax_rate': '13', 'delivery_on': '2026-12-01'}
        update_order_details(self.db, order_id, header=header, lines=[line, dict(line, id='', product_code='002')], expected_ids=[str(line_id)], expected_revision=0, actor_id=1)
        with connect(self.db) as db:
            rows = db.execute('SELECT * FROM sales_order_lines_v2 ORDER BY line_no').fetchall()
            self.assertEqual((rows[0]['id'], rows[0]['quantity'], rows[1]['product_code']), (line_id, '5', '002'))
        with self.assertRaisesRegex(ValueError, '明细已变化'):
            update_order_details(self.db, order_id, header=header, lines=[line], expected_ids=[str(line_id)], expected_revision=1, actor_id=1)
        with self.assertRaisesRegex(ValueError, '订单已变化'):
            update_order_details(self.db, order_id, header=header, lines=[line], expected_ids=[str(line_id)], expected_revision=0, actor_id=1)
        set_order_approval(self.db, order_id, approve=True, actor_id=1)
        with self.assertRaisesRegex(ValueError, '未审核'):
            update_order_details(self.db, order_id, header=header, lines=[line], expected_ids=[str(line_id)], expected_revision=1, actor_id=1)

    def test_web_preview_commit_csrf_and_replay(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        app.secret_key = "test"
        app.add_url_rule("/legacy", endpoint="materials_erp_home", view_func=lambda: "legacy")
        register_sales_v2(app, db_path=lambda: self.db, require_access=lambda *_: None, current_user_id=lambda: 7, csrf_token=lambda: "csrf-test", can_write=lambda: True)
        register_operations_v2(app, db_path=lambda: self.db, require_access=lambda *_: None, current_user_id=lambda: 7, csrf_token=lambda: "csrf-test", can_write=lambda: True)
        client = app.test_client()
        book = Workbook()
        ws = book.active
        ws.append(["销售合同", "合同日期", "客户编号", "客户简称", "客户合同", "产品编号", "合同数量", "厂商简称", "交货日期", "中文品名", "合同备注"])
        ws.append(["SO-3", "2026-10-01", "C1", "客户", "PO1", "001", 2, "任意", "2026-11-01", "产品", ""])
        content = BytesIO()
        book.save(content)
        self.assertEqual(client.post("/materials-erp/v2/sales/import", data={"csrf_token":"wrong", "file":(BytesIO(content.getvalue()), "a.xlsx")}).status_code, 403)
        preview = client.post("/materials-erp/v2/sales/import", data={"csrf_token":"csrf-test", "file":(BytesIO(content.getvalue()), "a.xlsx")})
        self.assertEqual(preview.status_code, 302)
        self.assertIn("SO-3", client.get(preview.location).get_data(as_text=True))
        commit = client.post(preview.location, data={"csrf_token":"csrf-test", "mode":"新增"})
        self.assertEqual(commit.status_code, 302)
        self.assertIn("SO-3", client.get("/materials-erp/v2/sales").get_data(as_text=True))
        with connect(self.db) as db:
            order_id = db.execute('SELECT id FROM sales_orders_v2').fetchone()[0]
            line_id = db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        detail = f'/materials-erp/v2/sales/{order_id}'
        self.assertEqual(client.post(detail, data={'csrf_token': 'csrf-test', 'currency': 'USD', 'line_id': str(line_id), f'tax_price:{line_id}': '2.5', f'tax_rate:{line_id}': '13'}).status_code, 302)
        with connect(self.db) as db:
            row = db.execute('SELECT tax_price,tax_rate FROM sales_order_lines_v2').fetchone()
            self.assertEqual((row['tax_price'], row['tax_rate']), ('2.5', '13'))
        form = {'csrf_token': 'csrf-test', 'edit_details': '1', 'revision': '1', 'order_on': '2026-10-01', 'customer_code': 'C1', 'customer_name': '客户', 'currency': 'USD', 'line_id': str(line_id), f'product_code:{line_id}': '001', f'product_name:{line_id}': '产品', f'quantity:{line_id}': '4', f'unit:{line_id}': '个', f'delivery_on:{line_id}': '2026-11-01', f'tax_price:{line_id}': '2.5', f'tax_rate:{line_id}': '13', 'product_code:new1': '002', 'product_name:new1': '新产品', 'quantity:new1': '3', 'unit:new1': '个', 'delivery_on:new1': '2026-11-02', 'tax_price:new1': '1', 'tax_rate:new1': '0'}
        self.assertEqual(client.post(detail, data=form).status_code, 302)
        self.assertIn('新产品', client.get(detail).get_data(as_text=True))
        self.assertIn('13.00 USD', client.get(detail).get_data(as_text=True))
        self.assertEqual(client.post(f'/materials-erp/v2/sales/{order_id}/approval', data={'csrf_token': 'csrf-test', 'action': '审核'}).status_code, 302)
        self.assertEqual(client.post(detail, data={'csrf_token': 'csrf-test', 'currency': 'USD', 'line_id': str(line_id), f'tax_price:{line_id}': '3', f'tax_rate:{line_id}': '13'}).status_code, 409)

        self.assertEqual(client.post(preview.location, data={"csrf_token":"csrf-test", "mode":"新增"}).status_code, 409)
        self.assertEqual(client.get(preview.location + "/errors").status_code, 200)


if __name__ == "__main__":
    unittest.main()
