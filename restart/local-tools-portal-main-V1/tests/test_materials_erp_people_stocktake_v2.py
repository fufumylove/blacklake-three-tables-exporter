"""Stocktake participants are transactional historical identities, not approvers."""
import unittest
from tests import test_materials_erp_people_inventory_v2 as people_fixtures
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.stocktake_store import (
    create_stocktake, update_stocktake, change_stocktake_draft, set_stocktake_approval,
)
from portal_tools.materials_erp.inventory_store import stock_balance


class StocktakePeopleTests(unittest.TestCase):
    setUp = people_fixtures.InventoryPeopleTests.setUp

    def count_line(self, count='2'):
        return dict(product_id=self.raw, warehouse_id=self.warehouse, location_id=self.location, counted=count)

    def create(self, **overrides):
        return create_stocktake(self.db, **dict(dict(doc_no='COUNT-PEOPLE', lines=[self.count_line()], actor_id=1, people=self.people), **overrides))

    def state(self, identifier):
        with connect(self.db) as db:
            doc = dict(db.execute('SELECT * FROM erp_stocktakes_v2 WHERE id=?', (identifier,)).fetchone())
            lines = [dict(r) for r in db.execute('SELECT * FROM erp_stocktake_lines_v2 WHERE stocktake_id=? ORDER BY id', (identifier,))]
        return doc, lines

    def edit(self, identifier, **overrides):
        doc, lines = self.state(identifier)
        update_stocktake(self.db, identifier, **dict(dict(doc_no=doc['doc_no'], lines=lines, expected_revision=doc['revision'], actor_id=1), **overrides))

    def test_snapshot_survives_master_change_and_adjustments_preserve_each_approval(self):
        identifier = self.create()
        before, _ = self.state(identifier)
        with connect(self.db) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='已调岗',active=0,department_id=? WHERE id=?", (self.other, self.employee))
            db.execute("UPDATE erp_basic_records_v2 SET name='新部门名',active=0 WHERE id=?", (self.department,))
        self.edit(identifier)  # Old clients omit these fields.
        self.edit(identifier, people=self.people)
        doc, _ = self.state(identifier)
        self.assertEqual(doc['employee_json'], before['employee_json'])
        self.assertEqual(doc['department_json'], before['department_json'])
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)
        url = f'/materials-erp/v2/inventory/stocktake/{identifier}'
        page = self.client.get(url).get_data(as_text=True)
        self.assertIn('保留原单资料 · 演示仓管员', page)
        set_stocktake_approval(self.db, identifier, approve=True, expected_revision=2, actor_id=99)
        page = self.client.get(url).get_data(as_text=True)
        self.assertNotIn('id="stocktake-editor"', page)
        self.assertIn('E1 · 演示仓管员', page)
        with self.assertRaisesRegex(ValueError, '状态'):
            self.edit(identifier, people={'employee_id': ''})
        set_stocktake_approval(self.db, identifier, approve=False, expected_revision=3, actor_id=99)
        self.edit(identifier, people={'department_id': '', 'employee_id': ''})
        set_stocktake_approval(self.db, identifier, approve=True, expected_revision=5, actor_id=99)
        with connect(self.db) as db:
            adjustments = db.execute('SELECT d.* FROM erp_stocktake_docs_v2 s JOIN erp_inventory_docs_v2 d ON d.id=s.doc_id WHERE s.stocktake_id=? ORDER BY d.id', (identifier,)).fetchall()
        self.assertEqual(len(adjustments), 2)
        self.assertEqual(adjustments[0]['employee_json'], before['employee_json'])
        self.assertEqual(adjustments[0]['created_by'], 99)
        self.assertIsNone(adjustments[1]['employee_id'])
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 2)
        print_page = self.client.get(f"/materials-erp/v2/print/inventory/{adjustments[0]['id']}").get_data(as_text=True)
        self.assertIn('E1 · 演示仓管员', print_page)

    def test_people_and_lines_rollback_and_clear_and_trash_preserve(self):
        identifier = self.create()
        before = self.state(identifier)
        for people in [dict(self.people, department_id=self.other), dict(employee_id=self.department), dict(employee_id='１'), dict(employee_id=999), dict(self.people, department_id='')]:
            with self.subTest(people=people), self.assertRaises(ValueError):
                self.edit(identifier, doc_no='CHANGED', lines=[self.count_line('8')], people=people)
            self.assertEqual(self.state(identifier), before)
        for changes in [dict(expected_revision=-1), dict(lines=[self.count_line('-1')]), dict(lines=[self.count_line(), self.count_line()])]:
            with self.assertRaises(ValueError):
                self.edit(identifier, people={'department_id': '', 'employee_id': ''}, **changes)
            self.assertEqual(self.state(identifier), before)
        with connect(self.db) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (self.employee,))
        with self.assertRaisesRegex(ValueError, '停用'):
            self.create(doc_no='BAD')
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stocktakes_v2').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM erp_operation_log_v2 WHERE entity='stocktake' AND entity_id=?", (identifier,)).fetchone()[0], 1)
        for rev, action in enumerate(['删除', '恢复', '重新取账面数']):
            change_stocktake_draft(self.db, identifier, action=action, expected_revision=rev, reason='演示核对', actor_id=1)
            self.assertEqual(self.state(identifier)[0]['employee_json'], before[0]['employee_json'])
        self.edit(identifier, people={'department_id': self.other, 'employee_id': ''})
        self.assertIsNone(self.state(identifier)[0]['employee_id'])
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)

    def test_http_create_detail_error_recovery_permissions_list_and_print(self):
        form = dict(csrf_token='csrf', kind='物料清点', doc_no='WEB-COUNT-PEOPLE', product_id=self.raw, location_id=self.location, quantity='3', **self.people)
        listing = '/materials-erp/v2/inventory?kind=物料清点'
        response = self.client.post(listing, data=dict(form, department_id=self.other))
        self.assertEqual(response.status_code, 400)
        self.assertIn('盘点人不属于所选盘点部门', response.get_data(as_text=True))
        self.assertEqual(self.client.post(listing, data=form).status_code, 302)
        with connect(self.db) as db:
            identifier = db.execute('SELECT id FROM erp_stocktakes_v2').fetchone()[0]
        before = self.state(identifier)
        url = f'/materials-erp/v2/inventory/stocktake/{identifier}'
        post = dict(form, action='保存', revision=0, counted='4', department_id=self.other)
        self.denied = True
        self.assertEqual(self.client.post(url, data=post).status_code, 403)
        self.denied = False
        self.assertEqual(self.client.post(url, data=dict(post, csrf_token='bad')).status_code, 403)
        response = self.client.post(url, data=post)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('盘点人不属于所选盘点部门', page)
        self.assertIn(f'value="{self.employee}" data-department-id="{self.department}" selected', page)
        self.assertIn('value="4"', page)
        self.assertEqual(self.state(identifier), before)
        post['department_id'] = self.department
        self.assertEqual(self.client.post(url, data=post).status_code, 302)
        self.assertEqual(self.client.post(url, data=post).status_code, 400)
        page = self.client.get(listing + '&q=演示仓管员').get_data(as_text=True)
        self.assertIn('WEB-COUNT-PEOPLE', page)
        self.assertIn('E1 · 演示仓管员', page)
        page = self.client.get(f'/materials-erp/v2/print/stocktake/{identifier}').get_data(as_text=True)
        self.assertIn('盘点部门', page)
        self.assertIn('盘点人', page)
        self.assertIn('E1 · 演示仓管员', page)
        legacy = self.create(doc_no='LEGACY', people=None)
        page = self.client.get(f'/materials-erp/v2/inventory/stocktake/{legacy}').get_data(as_text=True)
        self.assertNotIn('value="None"', page)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 0)
