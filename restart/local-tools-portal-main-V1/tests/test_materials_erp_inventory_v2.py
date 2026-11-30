import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from portal_tools.materials_erp.inventory_store import (
    add_master, approve_bom, approve_inventory_doc, approve_task,
    create_bom, create_inventory_doc, create_task_from_sales,
    reverse_inventory_doc, reverse_task, stock_balance, reverse_bom, update_bom, update_task, update_inventory_quantities,
)
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval, shortage_plan, create_purchase_from_plan, update_purchase_order, delete_purchase_draft
from portal_tools.materials_erp.stocktake_store import create_stocktake, set_stocktake_approval
from portal_tools.materials_erp.sales_store import connect, import_orders, set_order_approval


class InventoryWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "erp.db"
        self.finish = add_master(self.db, "product", code="F01", name="成品", unit="个", actor_id=1)
        self.raw = add_master(self.db, "product", code="M01", name="原料", unit="米", actor_id=1)
        self.warehouse = add_master(self.db, "warehouse", code="W01", name="仓库", actor_id=1)
        self.location = add_master(self.db, "location", code="L01", name="库位", warehouse_id=self.warehouse, actor_id=1)

    def doc(self, no, kind, product, qty, task=None, **source):
        return create_inventory_doc(self.db, doc_no=no, kind=kind, task_id=task, actor_id=1, lines=[{"product_id": product, "warehouse_id": self.warehouse, "location_id": self.location, "quantity": qty, **source}])

    def task(self):
        item = {"source_row": 4, "order_no": "SO1", "order_on": "2026-10-01", "customer_code": "C1", "customer_name": "客户", "po_number": "PO1", "currency": "人民币", "notes": "", "product_code": "F01", "product_name": "成品", "unit": "个", "quantity": "10", "tax_price": "1", "delivery_on": "2026-11-01"}
        import_orders(self.db, {"items": [item], "errors": []}, mode="新增", actor_id=1)
        with connect(self.db) as db:
            order_id = db.execute("SELECT id FROM sales_orders_v2").fetchone()[0]
            line_id = db.execute("SELECT id FROM sales_order_lines_v2").fetchone()[0]
        set_order_approval(self.db, order_id, approve=True, actor_id=1)
        bom = create_bom(self.db, product_id=self.finish, version="1", lines=[{"material_id": self.raw, "usage": "2"}], actor_id=1)
        approve_bom(self.db, bom, actor_id=1)
        task = create_task_from_sales(self.db, sales_line_id=line_id, bom_id=bom, warehouse_id=self.warehouse, task_no="P1", task_quantity="10", actor_id=1)
        approve_task(self.db, task, 1)
        return task, order_id

    def test_inventory_edit_after_reversal_preserves_history_and_stock(self):
        doc = self.doc('IN-EDIT', '其他入库', self.raw, '10')
        with connect(self.db) as db:
            line = str(db.execute('SELECT id FROM erp_inventory_lines_v2 WHERE doc_id=?', (doc,)).fetchone()[0])
        approve_inventory_doc(self.db, doc, 1)
        with self.assertRaisesRegex(ValueError, '未审核'):
            update_inventory_quantities(self.db, doc, doc_no='IN-EDIT', quantities={line:'20'}, expected_revision=1, actor_id=1)
        reverse_inventory_doc(self.db, doc, 1)
        with self.assertRaisesRegex(ValueError, '已变化'):
            update_inventory_quantities(self.db, doc, doc_no='IN-EDIT', quantities={line:'20'}, expected_revision=0, actor_id=1)
        update_inventory_quantities(self.db, doc, doc_no='IN-EDIT', quantities={line:'20'}, expected_revision=2, actor_id=1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)
        approve_inventory_doc(self.db, doc, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 20)
        reverse_inventory_doc(self.db, doc, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)
        with connect(self.db) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT delta FROM erp_stock_movements_v2 WHERE doc_id=? ORDER BY id', (doc,))], ['10', '-10', '20', '-20'])
        with self.assertRaisesRegex(ValueError, '明细已变化'):
            update_inventory_quantities(self.db, doc, doc_no='IN-EDIT', quantities={}, expected_revision=5, actor_id=1)

    def test_task_edit_recalculates_and_rejects_stale_or_excess_quantity(self):
        task, order = self.task()
        with connect(self.db) as db:
            before = dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone())
        args = dict(task_no='P1', bom_id=before['bom_id'], warehouse_id=self.warehouse, task_quantity='6', expected_revision=1, actor_id=1)
        with self.assertRaisesRegex(ValueError, '未审核'):
            update_task(self.db, task, **args)
        reverse_task(self.db, task, 1)
        with self.assertRaisesRegex(ValueError, '已变化'):
            update_task(self.db, task, **args)
        args['expected_revision'] = 2
        update_task(self.db, task, **args)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT required FROM erp_reservations_v2 WHERE task_id=?', (task,)).fetchone()[0], '12')
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['reserved'], 0)
        create_task_from_sales(self.db, sales_line_id=before['sales_line_id'], bom_id=before['bom_id'], warehouse_id=self.warehouse, task_no='P2', task_quantity='4', actor_id=1)
        args.update(task_quantity='7', expected_revision=3)
        with self.assertRaisesRegex(ValueError, '超过销售'):
            update_task(self.db, task, **args)
        args.update(task_quantity='6', expected_revision=3)
        update_task(self.db, task, **args)
        approve_task(self.db, task, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['reserved'], 12)
        self.doc('ISSUE-DRAFT', '生产领料', self.raw, '1', task)
        with self.assertRaisesRegex(ValueError, '下游'):
            reverse_task(self.db, task, 1)

    def test_reservation_negative_stock_and_approval_cycle(self):
        receipt = self.doc("IN1", "其他入库", self.raw, "5")
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 0)
        approve_inventory_doc(self.db, receipt, 1)
        task, order_id = self.task()
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse), {"actual": Decimal(5), "reserved": Decimal(20), "available": Decimal(-15)})
        plan = shortage_plan(self.db, [task])
        self.assertEqual((plan[0]["required"], plan[0]["shortage"]), (Decimal(20), Decimal(15)))
        issue = self.doc("ISSUE1", "生产领料", self.raw, "10", task)
        with self.assertRaisesRegex(ValueError, "库存不足"):
            approve_inventory_doc(self.db, issue, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 5)
        extra = self.doc("IN2", "其他入库", self.raw, "15")
        approve_inventory_doc(self.db, extra, 1)
        approve_inventory_doc(self.db, issue, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse), {"actual": Decimal(10), "reserved": Decimal(10), "available": Decimal(0)})
        with self.assertRaises(ValueError):
            reverse_task(self.db, task, 1)
        with self.assertRaises(ValueError):
            set_order_approval(self.db, order_id, approve=False, actor_id=1)
        reverse_inventory_doc(self.db, issue, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["reserved"], 20)
        approve_inventory_doc(self.db, issue, 1)
        finished = self.doc("FIN1", "完工入库", self.finish, "10", task)
        approve_inventory_doc(self.db, finished, 1)
        with connect(self.db) as db:
            sales_line = db.execute("SELECT id FROM sales_order_lines_v2 WHERE order_id=?", (order_id,)).fetchone()[0]
        with self.assertRaisesRegex(ValueError, "完工入库"):
            reverse_inventory_doc(self.db, issue, 1)
        shipment = self.doc("OUT1", "销售出库", self.finish, "10", sales_line_id=sales_line)
        approve_inventory_doc(self.db, shipment, 1)
        with self.assertRaisesRegex(ValueError, "库存不足"):
            reverse_inventory_doc(self.db, finished, 1)
        reverse_inventory_doc(self.db, shipment, 1)
        reverse_inventory_doc(self.db, finished, 1)
        self.assertEqual(stock_balance(self.db, self.finish, self.warehouse)["actual"], 0)

    def test_bom_edit_revision_and_referenced_version_lock(self):
        bom = create_bom(self.db, product_id=self.finish, version='editable', lines=[{'material_id': self.raw, 'usage': '2'}], actor_id=1)
        approve_bom(self.db, bom, 1)
        with self.assertRaisesRegex(ValueError, '未审核'):
            update_bom(self.db, bom, version='editable', lines=[{'material_id': self.raw, 'usage': '3'}], expected_revision=1, actor_id=1)
        reverse_bom(self.db, bom, 1)
        update_bom(self.db, bom, version='editable', lines=[{'material_id': self.raw, 'usage': '3'}], expected_revision=2, actor_id=1)
        with self.assertRaisesRegex(ValueError, '已变化'):
            update_bom(self.db, bom, version='editable', lines=[{'material_id': self.raw, 'usage': '4'}], expected_revision=2, actor_id=1)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT usage FROM erp_bom_lines_v2 WHERE bom_id=?', (bom,)).fetchone()[0], '3')
        task, _ = self.task()
        with connect(self.db) as db:
            used = db.execute('SELECT bom_id FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone()[0]
        with self.assertRaisesRegex(ValueError, '生产任务引用'):
            reverse_bom(self.db, used, 1)

    def test_purchase_receipts_cannot_exceed_order_or_reverse_source(self):
        order = create_purchase_order(self.db, order_no="PO1", supplier="供应商", currency="人民币", lines=[{"product_id": self.raw, "quantity": "10", "tax_price": "2", "tax_rate": "13"}], actor_id=1)
        set_purchase_approval(self.db, order, approve=True, actor_id=1)
        with connect(self.db) as db:
            line = db.execute("SELECT id FROM erp_purchase_lines_v2 WHERE order_id=?", (order,)).fetchone()[0]
        first = self.doc("R1", "采购入库", self.raw, "6", purchase_line_id=line)
        second = self.doc("R2", "采购入库", self.raw, "5", purchase_line_id=line)
        approve_inventory_doc(self.db, first, 1)
        with self.assertRaisesRegex(ValueError, "超过来源订单"):
            approve_inventory_doc(self.db, second, 1)
        with self.assertRaisesRegex(ValueError, "已有入库单"):
            set_purchase_approval(self.db, order, approve=False, actor_id=1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 6)
        reverse_inventory_doc(self.db, first, 1)
        approve_inventory_doc(self.db, second, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 5)

    def test_planned_purchase_stale_replay_and_receipt(self):
        task, _ = self.task()
        plan = shortage_plan(self.db, [task])
        key = f"{task}:{self.raw}:{self.warehouse}"
        expected = {key: str(plan[0]['shortage'])}
        adjustments = {key: {'quantity': '20', 'tax_price': '2', 'tax_rate': '13'}}
        order = create_purchase_from_plan(self.db, task_ids=[task], expected=expected, adjustments=adjustments, nonce='once', order_no='PLAN', supplier='供应商', currency='人民币', actor_id=1)
        self.assertEqual(shortage_plan(self.db, [task])[0]['shortage'], 0)
        with self.assertRaisesRegex(ValueError, '已经提交'):
            create_purchase_from_plan(self.db, task_ids=[task], expected=expected, adjustments=adjustments, nonce='once', order_no='AGAIN', supplier='供应商', currency='人民币', actor_id=1)
        with self.assertRaisesRegex(ValueError, '重新计算'):
            create_purchase_from_plan(self.db, task_ids=[task], expected=expected, adjustments=adjustments, nonce='other', order_no='STALE', supplier='供应商', currency='人民币', actor_id=1)
        set_purchase_approval(self.db, order, approve=True, actor_id=1)
        with connect(self.db) as db:
            line = db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=?', (order,)).fetchone()[0]
        receipt = self.doc('PLAN-IN', '采购入库', self.raw, '10', purchase_line_id=line)
        approve_inventory_doc(self.db, receipt, 1)
        updated = shortage_plan(self.db, [task])[0]
        self.assertEqual((updated['actual'], updated['pending'], updated['shortage']), (Decimal(10), Decimal(10), Decimal(0)))
        with self.assertRaisesRegex(ValueError, '采购订单'):
            reverse_task(self.db, task, 1)

    def test_planned_draft_edit_and_delete_release_shortage(self):
        task, _ = self.task()
        key = f'{task}:{self.raw}:{self.warehouse}'
        order = create_purchase_from_plan(self.db, task_ids=[task], expected={key: '20'}, adjustments={key: {'quantity': '20', 'tax_price': '2', 'tax_rate': '13'}}, nonce='draft', order_no='P-DRAFT', supplier='供应商', currency='人民币', actor_id=1)
        with connect(self.db) as db:
            line_id = db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=?', (order,)).fetchone()[0]
        lines = [{'id': str(line_id), 'product_id': self.raw, 'quantity': '12', 'tax_price': '3', 'tax_rate': '13'}]
        update_purchase_order(self.db, order, supplier='新供应商', currency='USD', lines=lines, expected_ids=[str(line_id)], expected_revision=0, actor_id=1)
        self.assertEqual(shortage_plan(self.db, [task])[0]['shortage'], Decimal(8))
        with self.assertRaisesRegex(ValueError, '已变化'):
            delete_purchase_draft(self.db, order, expected_revision=0, actor_id=1)
        with self.assertRaisesRegex(ValueError, '不能更换商品'):
            update_purchase_order(self.db, order, supplier='供应商', currency='USD', lines=[dict(lines[0], product_id=self.finish)], expected_ids=[str(line_id)], expected_revision=1, actor_id=1)
        delete_purchase_draft(self.db, order, expected_revision=1, actor_id=1)
        self.assertEqual(shortage_plan(self.db, [task])[0]['shortage'], Decimal(20))
        reverse_task(self.db, task, 1)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status FROM erp_purchase_orders_v2 WHERE id=?', (order,)).fetchone()[0], '已删除')

    def test_stocktake_snapshot_and_reversal(self):
        initial = self.doc("OPEN", "其他入库", self.raw, "10")
        approve_inventory_doc(self.db, initial, 1)
        line = {"product_id": self.raw, "warehouse_id": self.warehouse, "location_id": self.location, "counted": "7"}
        count = create_stocktake(self.db, doc_no="COUNT1", lines=[line], actor_id=1)
        set_stocktake_approval(self.db, count, approve=True, actor_id=1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 7)
        with connect(self.db) as db:
            generated = db.execute("SELECT doc_id FROM erp_stocktake_docs_v2 WHERE stocktake_id=?", (count,)).fetchone()[0]
        with self.assertRaisesRegex(ValueError, "盘点单"):
            reverse_inventory_doc(self.db, generated, 1)
        set_stocktake_approval(self.db, count, approve=False, actor_id=1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 10)
        extra = self.doc("EXTRA", "其他入库", self.raw, "1")
        approve_inventory_doc(self.db, extra, 1)
        with self.assertRaisesRegex(ValueError, "重新盘点"):
            set_stocktake_approval(self.db, count, approve=True, actor_id=1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 11)

    def test_aggregate_duplicate_lines_cannot_overdraw(self):
        incoming = self.doc("IN", "其他入库", self.raw, "1")
        approve_inventory_doc(self.db, incoming, 1)
        lines = [{"product_id": self.raw, "warehouse_id": self.warehouse, "location_id": self.location, "quantity": "0.6"}] * 2
        doc = create_inventory_doc(self.db, doc_no="OUT", kind="其他出库", lines=lines, actor_id=1)
        with self.assertRaisesRegex(ValueError, "库存不足"):
            approve_inventory_doc(self.db, doc, 1)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)["actual"], 1)

    def test_stock_grid_tracks_approved_reservations_after_reversal(self):
        from flask import Flask
        from portal_tools.materials_erp.stock_query import stock_grid
        app=Flask(__name__)
        app.add_url_rule('/stock',endpoint='materials_erp_v2_inventory',view_func=lambda:'')
        task,_=self.task()
        doc=self.doc('GRID-IN','其他入库',self.raw,'0.123456')
        approve_inventory_doc(self.db,doc,1)
        def query(url):
            with app.test_request_context(url),connect(self.db) as db:
                return stock_grid(db)
        shortage=query('/stock?stock_state=shortage')
        self.assertEqual(shortage['count'],1)
        self.assertEqual(shortage['rows'][0]['reserved'],Decimal('20'))
        self.assertEqual(shortage['rows'][0]['available'],Decimal('-19.876544'))
        reverse_task(self.db,task,1)
        self.assertEqual(query('/stock?stock_state=shortage')['count'],0)
        self.assertEqual(query('/stock')['rows'][0]['reserved'],0)


if __name__ == "__main__":
    unittest.main()
