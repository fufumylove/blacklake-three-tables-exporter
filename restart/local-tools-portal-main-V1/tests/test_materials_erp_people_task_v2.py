"""Task participants, historical labels and atomic production requirements."""
import unittest
from tests import test_materials_erp_people_inventory_v2 as fixtures
from portal_tools.materials_erp.inventory_store import (
    create_task_from_sales, update_task, approve_task, reverse_task, stock_balance,
)
from portal_tools.materials_erp.task_lifecycle import change_task_state
from portal_tools.materials_erp.sales_store import connect


class TaskPeopleTests(unittest.TestCase):
    task = fixtures.InventoryPeopleTests.task

    def setUp(self):
        fixtures.InventoryPeopleTests.setUp(self)
        self.identifier, self.order = self.task()
        reverse_task(self.db, self.identifier, 1)

    def state(self):
        with connect(self.db) as db:
            return (dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?',(self.identifier,)).fetchone()),
                    [dict(r) for r in db.execute('SELECT * FROM erp_reservations_v2 WHERE task_id=? ORDER BY id',(self.identifier,))])

    def edit(self, **kw):
        task,_ = self.state()
        update_task(self.db,self.identifier,**dict(dict(task_no=task['task_no'],bom_id=task['bom_id'],warehouse_id=self.warehouse,
                    task_quantity=task['quantity'],expected_revision=task['revision'],actor_id=1),**kw))

    def create(self, **kw):
        task,_ = self.state()
        return create_task_from_sales(self.db,**dict(dict(sales_line_id=task['sales_line_id'],bom_id=task['bom_id'],warehouse_id=self.warehouse,
                    task_no='P2',task_quantity='5',actor_id=1,people=self.people),**kw))

    def test_history_survives_disabled_and_moved_people_and_lifecycle(self):
        self.edit(people=self.people)
        before,_=self.state()
        with connect(self.db) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='已调岗',active=0,department_id=? WHERE id=?",(self.other,self.employee))
            db.execute("UPDATE erp_basic_records_v2 SET name='已改名',active=0 WHERE id=?",(self.department,))
        self.edit()  # legacy clients retain existing snapshots
        self.edit(people=self.people)
        for field in ('department_json','employee_json'):
            self.assertEqual(self.state()[0][field],before[field])
        url=f'/materials-erp/v2/production/task/{self.identifier}'
        self.assertIn('保留原单资料 · 演示仓管员',self.client.get(url).get_data(as_text=True))
        approve_task(self.db,self.identifier,99)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'],20)
        with self.assertRaisesRegex(ValueError,'未审核'):
            self.edit(people={'department_id':'','employee_id':''})
        page=self.client.get(url).get_data(as_text=True)
        for value in ['生产部门','生产负责人','E1 · 演示仓管员','客户 PO','PO1','2026-11-01']:
            self.assertIn(value,page)
        self.assertNotIn('id="task-editor"',page)
        self.assertIn('E1 · 演示仓管员',self.client.get(f'/materials-erp/v2/print/task/{self.identifier}').get_data(as_text=True))
        reverse_task(self.db,self.identifier,99)
        for action in ['取消','恢复','删除','恢复']:
            change_task_state(self.db,self.identifier,action=action,expected_revision=self.state()[0]['revision'],reason='测试',actor_id=1)
            self.assertEqual(self.state()[0]['employee_json'],before['employee_json'])
        self.edit(people={'department_id':'','employee_id':''})
        self.assertIsNone(self.state()[0]['employee_id'])
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'],0)

    def test_atomic_identity_and_quantity_validation_on_create_and_edit(self):
        self.edit(people=self.people,task_quantity='5')
        before=self.state()
        for changes in [dict(people=dict(self.people,department_id=self.other)),dict(people={'employee_id':self.department}),
                        dict(people={'employee_id':'１'}),dict(task_quantity='11'),dict(expected_revision=-1),dict(bom_id=999)]:
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                self.edit(**changes)
            self.assertEqual(self.state(),before)
        for people in [dict(self.people,department_id=self.other),dict(employee_id=999)]:
            with self.assertRaises(ValueError):
                self.create(people=people)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_production_tasks_v2').fetchone()[0],1)
        other=self.create()
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT employee_id FROM erp_production_tasks_v2 WHERE id=?',(other,)).fetchone()[0],self.employee)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['reserved'],0)

    def test_http_new_source_detail_list_print_and_guards(self):
        self.edit(task_quantity='4')
        task,_=self.state()
        source=f"/materials-erp/v2/production/from-sales/{task['sales_line_id']}"
        form=dict(csrf_token='csrf',task_no='SOURCE-PEOPLE',bom_id=task['bom_id'],warehouse_id=self.warehouse,quantity='2',**self.people)
        response=self.client.post(source,data=dict(form,department_id=self.other))
        self.assertEqual(response.status_code,400)
        page=response.get_data(as_text=True)
        self.assertIn('生产负责人不属于所选生产部门',page)
        self.assertIn('value="SOURCE-PEOPLE"',page)
        self.assertIn('data-has-submitted="1"',page)
        self.assertEqual(self.client.post(source,data=form).status_code,302)
        response=self.client.post('/materials-erp/v2/production?view=tasks',data=dict(form,action='新建任务',task_no='LIST-PEOPLE',sales_line_id=task['sales_line_id']))
        self.assertEqual(response.status_code,302)
        url=f'/materials-erp/v2/production/task/{self.identifier}'
        edit=dict(form,task_no=task['task_no'],revision=task['revision'],quantity='4')
        self.assertEqual(self.client.post(url,data=dict(edit,csrf_token='bad')).status_code,403)
        self.denied=True
        self.assertEqual(self.client.post(url,data=edit).status_code,403)
        self.assertEqual(self.client.post(source,data=dict(form,task_no='DENIED')).status_code,403)
        self.denied=False
        response=self.client.post(url,data=dict(edit,quantity='invalid'))
        self.assertEqual(response.status_code,400)
        self.assertIn('value="invalid"',response.get_data(as_text=True))
        self.assertIn(f'value="{self.employee}" data-department-id="{self.department}" selected',response.get_data(as_text=True))
        self.assertEqual(self.client.post(url,data=edit).status_code,302)
        self.assertEqual(self.client.post(url,data=edit).status_code,400)
        page=self.client.get('/materials-erp/v2/production?view=tasks&q=演示仓管员').get_data(as_text=True)
        for value in ['SOURCE-PEOPLE','LIST-PEOPLE','生产部门','生产负责人']:
            self.assertIn(value,page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_production_tasks_v2 WHERE employee_id=?',(self.employee,)).fetchone()[0],3)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)


if __name__ == '__main__':
    unittest.main()
