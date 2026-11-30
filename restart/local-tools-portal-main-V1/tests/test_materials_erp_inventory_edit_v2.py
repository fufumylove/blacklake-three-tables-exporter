"""Full edits/recovery must not lose movement evidence or consume retired lines."""
import json
import unittest
from pathlib import Path
from flask import Flask
from tests import test_materials_erp_inventory_v2 as fixtures
from portal_tools.materials_erp.inventory_store import (
    add_master, approve_inventory_doc, reverse_inventory_doc, stock_balance,
    reverse_task, approve_task, initialize,
)
from portal_tools.materials_erp.inventory_edit import update_inventory_doc, change_inventory_draft
from portal_tools.materials_erp.purchase_store import create_purchase_order, set_purchase_approval, update_purchase_order, _outstanding
from portal_tools.materials_erp.sales_store import connect, set_order_approval
from portal_tools.materials_erp.sales_query import fulfillment_for_order
from portal_tools.materials_erp.operations_web import register_operations_v2


class InventoryEditTest(unittest.TestCase):
    setUp = fixtures.InventoryWorkflowTest.setUp
    doc = fixtures.InventoryWorkflowTest.doc
    task = fixtures.InventoryWorkflowTest.task

    def state(self, identifier):
        with connect(self.db) as db:
            return dict(db.execute('SELECT * FROM erp_inventory_docs_v2 WHERE id=?', (identifier,)).fetchone())

    def rows(self, identifier):
        with connect(self.db) as db:
            return [dict(r) for r in db.execute('SELECT * FROM erp_inventory_lines_v2 WHERE doc_id=? AND retired=0', (identifier,))]

    def line(self, amount, product=None, location=None, **source):
        return dict(product_id=product or self.raw, warehouse_id=self.warehouse, location_id=location or self.location, quantity=amount, **source)

    def edit(self, identifier, lines, revision, task=None):
        update_inventory_doc(self.db, identifier, doc_no='EDITED', task_id=task, lines=lines, expected_revision=revision, actor_id=1)

    def action(self, identifier, action, revision):
        change_inventory_draft(self.db, identifier, action=action, expected_revision=revision, reason='核对调整', actor_id=1)

    def purchase(self, no='PO1'):
        order = create_purchase_order(self.db, order_no=no, supplier='工厂', currency='USD', lines=[dict(product_id=self.raw, quantity='20', tax_price='1', tax_rate='0')], actor_id=1)
        set_purchase_approval(self.db, order, approve=True, actor_id=1)
        with connect(self.db) as db:
            line = db.execute('SELECT id FROM erp_purchase_lines_v2 WHERE order_id=?', (order,)).fetchone()[0]
        return order, line

    def test_full_edit_after_reverse_retains_old_movements_and_only_posts_current_lines(self):
        other = add_master(self.db, 'location', code='L2', name='第二仓位', warehouse_id=self.warehouse, actor_id=1)
        identifier = self.doc('ORIGINAL', '其他入库', self.raw, '10')
        old_line = self.rows(identifier)[0]['id']
        approve_inventory_doc(self.db, identifier, 1)
        with self.assertRaisesRegex(ValueError, '未审核'):
            self.edit(identifier, [self.line('2', self.finish, other)], 1)
        reverse_inventory_doc(self.db, identifier, 1)
        self.edit(identifier, [self.line('2', self.finish, other), self.line('3', self.finish, other)], 2)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)
        self.assertEqual(stock_balance(self.db, self.finish, self.warehouse)['actual'], 0)
        approve_inventory_doc(self.db, identifier, 1, expected_revision=3)
        self.assertEqual(stock_balance(self.db, self.finish, self.warehouse)['actual'], 5)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT retired FROM erp_inventory_lines_v2 WHERE id=?', (old_line,)).fetchone()[0], 1)
            self.assertEqual([r[0] for r in db.execute('SELECT delta FROM erp_stock_movements_v2 WHERE line_id=?', (old_line,))], ['10', '-10'])
            snapshot = json.loads(db.execute("SELECT snapshot_json FROM erp_inventory_history_v2 WHERE action='修改前'").fetchone()[0])
            self.assertEqual((snapshot['doc']['doc_no'], snapshot['lines'][0]['code'], snapshot['lines'][0]['quantity']), ('ORIGINAL', 'M01', '10'))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        reverse_inventory_doc(self.db, identifier, 1, expected_revision=4)
        self.assertEqual(stock_balance(self.db, self.finish, self.warehouse)['actual'], 0)

    def test_trash_releases_source_guard_and_restores_only_current_sources(self):
        order, source = self.purchase()
        identifier = self.doc('RECEIPT', '采购入库', self.raw, '8', purchase_line_id=source)
        with self.assertRaisesRegex(ValueError, '已有入库'):
            set_purchase_approval(self.db, order, approve=False, actor_id=1)
        with self.assertRaisesRegex(ValueError, '操作原因'):
            change_inventory_draft(self.db, identifier, action='删除', expected_revision=0, reason='', actor_id=1)
        self.action(identifier, '删除', 0)
        set_purchase_approval(self.db, order, approve=False, actor_id=1)
        with self.assertRaisesRegex(ValueError, '已审核采购'):
            self.action(identifier, '恢复', 1)
        set_purchase_approval(self.db, order, approve=True, actor_id=1)
        self.action(identifier, '恢复', 1)
        self.assertEqual(self.rows(identifier)[0]['purchase_line_id'], source)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'], 0)
        self.action(identifier, '删除', 2)
        set_purchase_approval(self.db, order, approve=False, actor_id=1)
        with connect(self.db) as db:
            revision = db.execute('SELECT revision FROM erp_purchase_orders_v2 WHERE id=?', (order,)).fetchone()[0]
        update_purchase_order(self.db, order, supplier='工厂', currency='USD', lines=[dict(product_id=self.finish, quantity='20', tax_price='1', tax_rate='0')], expected_ids=[str(source)], expected_revision=revision, actor_id=1)
        set_purchase_approval(self.db, order, approve=True, actor_id=1)
        with self.assertRaisesRegex(ValueError, '来源订单明细已变化'):
            self.action(identifier, '恢复', 3)
        self.assertEqual(self.state(identifier)['status'], '已删除')

    def test_retired_purchase_lines_do_not_consume_capacity_and_history_keeps_source(self):
        order, source = self.purchase()
        identifier = self.doc('RECEIPT', '采购入库', self.raw, '20', purchase_line_id=source)
        approve_inventory_doc(self.db, identifier, 1)
        reverse_inventory_doc(self.db, identifier, 1)
        self.edit(identifier, [self.line('7', purchase_line_id=source), self.line('8', purchase_line_id=source)], 2)
        approve_inventory_doc(self.db, identifier, 1)
        with connect(self.db) as db:
            self.assertEqual(_outstanding(db)[1][self.raw], 5)
            snapshot = json.loads(db.execute("SELECT snapshot_json FROM erp_inventory_history_v2 WHERE action='修改前'").fetchone()[0])
            self.assertEqual(snapshot['lines'][0]['sources']['purchase_line_id']['order_no'], 'PO1')
        extra = self.doc('EXTRA', '采购入库', self.raw, '6', purchase_line_id=source)
        with self.assertRaisesRegex(ValueError, '超过来源'):
            approve_inventory_doc(self.db, extra, 1)
        reverse_inventory_doc(self.db, identifier, 1)
        self.action(identifier, '删除', 5)
        self.action(identifier, '恢复', 6)
        approve_inventory_doc(self.db, identifier, 1)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'], 15)

    def test_stale_and_invalid_edit_roll_back_and_approval_rechecks_masters(self):
        identifier = self.doc('DRAFT', '其他入库', self.raw, '1')
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.edit(identifier, [self.line('2')], 99)
        with self.assertRaisesRegex(ValueError, '商品不存在'):
            self.edit(identifier, [self.line('2'), self.line('3', 99999)], 0)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_inventory_history_v2').fetchone()[0], 0)
            db.execute('UPDATE erp_products_v2 SET active=0 WHERE id=?', (self.raw,))
        with self.assertRaisesRegex(ValueError, '已停用'):
            approve_inventory_doc(self.db, identifier, 1)
        self.assertEqual(self.rows(identifier)[0]['quantity'], '1')
        self.assertEqual(self.state(identifier)['revision'], 0)
        self.action(identifier, '删除', 0)
        with self.assertRaisesRegex(ValueError, '已停用'):
            self.action(identifier, '恢复', 1)

    def test_production_trash_releases_task_and_restore_rechecks_task_status(self):
        task, _ = self.task()
        identifier = self.doc('ISSUE', '生产领料', self.raw, '4', task)
        with self.assertRaisesRegex(ValueError, '领料商品'):
            self.edit(identifier, [self.line('3', self.finish)], 0, task)
        self.action(identifier, '删除', 0)
        reverse_task(self.db, task, 1)
        with self.assertRaisesRegex(ValueError, '未审核'):
            self.action(identifier, '恢复', 1)
        approve_task(self.db, task, 1)
        self.action(identifier, '恢复', 1)
        self.assertEqual(self.state(identifier)['task_id'], task)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'], 20)

    def test_sales_edit_and_trash_free_up_source_without_corrupting_fulfillment(self):
        task, order = self.task()
        with connect(self.db) as db:
            source = db.execute('SELECT sales_line_id FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone()[0]
        receipt = self.doc('STOCK', '其他入库', self.finish, '10')
        approve_inventory_doc(self.db, receipt, 1)
        identifier = self.doc('SHIP', '销售出库', self.finish, '4', sales_line_id=source)
        approve_inventory_doc(self.db, identifier, 1)
        reverse_inventory_doc(self.db, identifier, 1)
        self.edit(identifier, [self.line('3',self.finish,sales_line_id=source)], 2)
        approve_inventory_doc(self.db, identifier, 1)
        with connect(self.db) as db:
            lines = [dict(r) for r in db.execute('SELECT * FROM sales_order_lines_v2 WHERE order_id=?', (order,))]
            fulfillment_for_order(db, order, lines)
            self.assertEqual(lines[0]['shipped'], 3)
        self.assertEqual(stock_balance(self.db,self.finish,self.warehouse)['actual'], 7)

    def test_http_editor_error_retains_input_and_revision_and_hides_deleted_print(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        app.secret_key = 'test'
        allowed = {'view','create','approve','reverse','print'}
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda:'')
        register_operations_v2(app,db_path=lambda:self.db,require_access=lambda *_:None,current_user_id=lambda:1,csrf_token=lambda:'csrf',can_write=lambda:True,can_action=lambda module,action:action in allowed)
        client = app.test_client()
        identifier = self.doc('HTTP', '其他入库', self.raw, '1')
        url = f'/materials-erp/v2/inventory/document/{identifier}'
        form = dict(csrf_token='bad',action='保存',revision='0',doc_no='HTTP-CHANGED',product_id=[str(self.finish)],location_id=[str(self.location)],quantity=['4'])
        self.assertEqual(client.post(url,data=form).status_code,403)
        form['csrf_token']='csrf'
        form['quantity']=['-2']
        response = client.post(url,data=form)
        self.assertEqual(response.status_code,400)
        self.assertIn('value="HTTP-CHANGED"',response.get_data(as_text=True))
        self.assertIn('value="-2"',response.get_data(as_text=True))
        form['quantity']=['4']
        self.assertEqual(client.post(url,data=form).status_code,302)
        response=client.post(url,data=form)
        self.assertEqual(response.status_code,400)
        self.assertIn('name="revision" value="0"',response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_inventory_lines_v2 WHERE doc_id=? AND retired=0',(identifier,)).fetchone()[0],1)
        print_page=client.get(f'/materials-erp/v2/print/inventory/{identifier}').get_data(as_text=True)
        self.assertIn('F01',print_page)
        self.assertNotIn('M01',print_page)
        action=dict(csrf_token='csrf',action='删除',revision='1',reason='重制')
        self.assertEqual(client.post(url,data=action).status_code,302)
        self.assertNotIn('HTTP-CHANGED',client.get('/materials-erp/v2/inventory?kind=其他入库').get_data(as_text=True))
        self.assertIn('HTTP-CHANGED',client.get('/materials-erp/v2/inventory?kind=其他入库&trash=1').get_data(as_text=True))
        self.assertEqual(client.get(f'/materials-erp/v2/print/inventory/{identifier}').status_code,404)
        action.update(action='恢复',revision='2')
        allowed.remove('create')
        self.assertEqual(client.post(url,data=action).status_code,403)
        allowed.add('create')
        self.assertEqual(client.post(url,data=action).status_code,302)
        action.update(action='审核',revision='2')
        self.assertEqual(client.post(url,data=action).status_code,400)
        action['revision']='3'
        self.assertEqual(client.post(url,data=action).status_code,302)
        self.assertEqual(stock_balance(self.db,self.finish,self.warehouse)['actual'],4)
        allowed.remove('reverse')
        action.update(action='反审核',revision='4')
        self.assertEqual(client.post(url,data=action).status_code,403)
        allowed.remove('view')
        self.assertEqual(client.get(url).status_code,403)

    def test_readonly_task_link_respects_view_permission(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        denied = set()
        register_operations_v2(app, db_path=lambda: self.db, require_access=lambda *_: None,
            current_user_id=lambda: 1, csrf_token=lambda: 'csrf', can_write=lambda: True,
            can_action=lambda module, action: (module, action) not in denied)
        client = app.test_client()
        task, _ = self.task()
        receipt = self.doc('STOCK', '其他入库', self.raw, '10')
        approve_inventory_doc(self.db, receipt, 1)
        for kind, product in [('生产领料', self.raw), ('完工入库', self.finish)]:
            identifier = self.doc(kind, kind, product, '1', task=task)
            approve_inventory_doc(self.db, identifier, 1)
            url = f'/materials-erp/v2/inventory/document/{identifier}'
            page = client.get(url).get_data(as_text=True)
            target = f'href="/materials-erp/v2/production/task/{task}"'
            self.assertIn(target, page)
            self.assertIn('class="numeric">1', page)
            denied.add(('production', 'view'))
            page = client.get(url).get_data(as_text=True)
            self.assertNotIn(target, page)
            self.assertIn('<dt>生产任务</dt><dd>P1</dd>', page)
            denied.clear()


if __name__ == '__main__':
    unittest.main()
