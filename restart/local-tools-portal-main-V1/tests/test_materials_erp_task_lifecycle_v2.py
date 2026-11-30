import unittest
from pathlib import Path
from flask import Flask
from tests import test_materials_erp_inventory_v2 as fixtures
from portal_tools.materials_erp.task_lifecycle import change_task_state
from portal_tools.materials_erp.inventory_store import approve_task, reverse_task, stock_balance, create_task_from_sales
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.sales_query import fulfillment_for_order
from portal_tools.materials_erp.purchase_store import shortage_plan, create_purchase_from_plan
from portal_tools.materials_erp.operations_web import register_operations_v2


class TaskLifecycleTests(unittest.TestCase):
    setUp = fixtures.InventoryWorkflowTest.setUp
    task = fixtures.InventoryWorkflowTest.task
    doc = fixtures.InventoryWorkflowTest.doc

    def record(self, task):
        with connect(self.db) as db:
            return dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?',(task,)).fetchone())

    def change(self, task, action, **overrides):
        values = dict(expected_revision=self.record(task)['revision'], reason='测试调整原因', actor_id=1)
        values.update(overrides)
        return change_task_state(self.db,task,action=action,**values)

    def test_cancel_release_restore_and_soft_delete(self):
        task, order = self.task()
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['available'],-20)
        before = self.record(task)
        self.change(task,'取消')
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse),dict(actual=0,reserved=0,available=0))
        with connect(self.db) as db:
            lines=[dict(r) for r in db.execute('SELECT * FROM sales_order_lines_v2 WHERE order_id=?',(order,))]
            fulfillment_for_order(db,order,lines)
            self.assertEqual(lines[0]['planned'],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_stock_movements_v2').fetchone()[0],0)
        self.change(task,'恢复')
        self.assertEqual(self.record(task)['status'],'未审核')
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'],0)
        approve_task(self.db,task,1)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'],20)
        with self.assertRaises(ValueError):
            self.change(task,'删除')
        self.change(task,'取消')
        self.change(task,'删除')
        self.assertEqual(self.record(task)['sales_line_id'],before['sales_line_id'])
        self.change(task,'恢复')
        self.assertEqual(self.record(task)['status'],'未审核')

    def test_restore_capacity_version_and_disabled_material(self):
        task, _ = self.task()
        original=self.record(task)
        with self.assertRaisesRegex(ValueError,'已变化'):
            self.change(task,'取消',expected_revision=0)
        with self.assertRaises(ValueError):
            self.change(task,'取消',reason='')
        self.assertEqual(self.record(task),original)
        self.change(task,'取消')
        replacement=create_task_from_sales(self.db,sales_line_id=original['sales_line_id'],bom_id=original['bom_id'],warehouse_id=self.warehouse,task_no='REPLACEMENT',task_quantity='10',actor_id=1)
        with self.assertRaisesRegex(ValueError,'超过'):
            self.change(task,'恢复')
        self.assertEqual(self.record(task)['status'],'已取消')
        self.change(replacement,'删除')
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET active=0 WHERE id=?',(self.raw,))
        with self.assertRaisesRegex(ValueError,'停用'):
            self.change(task,'恢复')
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET active=1 WHERE id=?',(self.raw,))
        self.change(task,'恢复')
        with connect(self.db) as db:
            db.execute('UPDATE erp_warehouses_v2 SET active=0 WHERE id=?',(self.warehouse,))
        with self.assertRaisesRegex(ValueError,'停用'):
            approve_task(self.db,task,1)
        self.assertEqual(self.record(task)['status'],'未审核')

    def test_downstream_drafts_prevent_release(self):
        task, _ = self.task()
        self.doc('ISSUE','生产领料',self.raw,'1',task)
        with self.assertRaisesRegex(ValueError,'关联单据'):
            self.change(task,'取消')
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'],20)

    def test_purchase_plan_prevents_release(self):
        task, _ = self.task()
        plan=shortage_plan(self.db,[task])
        expected={f"{r['task_id']}:{r['product_id']}:{r['warehouse_id']}":r['shortage'] for r in plan}
        create_purchase_from_plan(self.db,task_ids=[task],expected=expected,order_no='PLAN',supplier='供应商',currency='USD',adjustments={key:{'quantity':qty} for key,qty in expected.items()},actor_id=1,nonce='test-plan')
        with self.assertRaisesRegex(ValueError,'关联单据'):
            self.change(task,'取消')
        self.assertEqual(self.record(task)['status'],'已审核')

    def test_web_permissions_recycle_filter_and_restore(self):
        task, _ = self.task()
        blocked = {'reverse'}
        app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        app.secret_key='test'
        app.add_url_rule('/sales',endpoint='materials_erp_sales_v2',view_func=lambda:'')
        register_operations_v2(app,db_path=lambda:self.db,require_access=lambda *_:None,current_user_id=lambda:1,csrf_token=lambda:'csrf',can_write=lambda:True,can_action=lambda m,a:a not in blocked)
        client=app.test_client()
        url=f'/materials-erp/v2/production/task/{task}'
        data=dict(csrf_token='csrf',revision=self.record(task)['revision'],action='取消',reason='取消验证')
        self.assertEqual(client.post(url,data=data).status_code,403)
        blocked.clear()
        data['csrf_token']='bad'
        self.assertEqual(client.post(url,data=data).status_code,403)
        data['csrf_token']='csrf'
        self.assertEqual(client.post(url,data=data).status_code,302)
        self.assertIn('不占用库存',client.get(url).get_data(as_text=True))
        self.change(task,'删除')
        self.assertNotIn(f'href="{url}"',client.get('/materials-erp/v2/production?view=tasks').get_data(as_text=True))
        self.assertIn(f'href="{url}"',client.get('/materials-erp/v2/production?view=tasks&task_status=已删除').get_data(as_text=True))
        self.assertEqual(client.get(f'/materials-erp/v2/print/task/{task}').status_code,404)
        data.update(action='恢复',revision=self.record(task)['revision'])
        self.assertEqual(client.post(url,data=data).status_code,302)
        self.assertEqual(self.record(task)['status'],'未审核')
