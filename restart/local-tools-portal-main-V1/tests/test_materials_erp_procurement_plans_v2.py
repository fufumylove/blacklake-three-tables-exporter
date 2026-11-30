"""Two-stage shortage planning, partial conversions, supplier grouping and rollback."""
import re
import unittest
from html import unescape

from tests import test_materials_erp_shortage_forms_v2 as shortage_fixtures
from portal_tools.materials_erp.inventory_store import add_master, stock_balance
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.procurement_plan_store import plan_rows
from portal_tools.materials_erp.purchase_contract import decode
from portal_tools.materials_erp.purchase_store import delete_purchase_draft, shortage_plan, update_purchase_order


class ProcurementPlansTest(unittest.TestCase):
    task = shortage_fixtures.ShortageFormsTest.task
    doc = shortage_fixtures.ShortageFormsTest.doc
    token = shortage_fixtures.ShortageFormsTest.token

    def setUp(self):
        shortage_fixtures.ShortageFormsTest.setUp(self)
        self.second_supplier = add_master(self.db, 'supplier', code='S2', name='供方乙', actor_id=1,
            fields={'contact_name': '联系人乙', 'payment_terms': '现款'})
        self.second = add_master(self.db, 'product', code='M02', name='织带', unit='米', actor_id=1)
        self.third = add_master(self.db, 'product', code='M03', name='线', unit='米', actor_id=1)
        with connect(self.db) as db:
            for product, supplier in [(self.raw,self.supplier),(self.second,self.second_supplier),(self.third,self.supplier)]:
                db.execute('UPDATE erp_products_v2 SET supplier_id=? WHERE id=?', (supplier, product))
            for product in [self.second,self.third]:
                db.execute('INSERT INTO erp_reservations_v2(task_id,material_id,warehouse_id,required) VALUES(?,?,?,?)',
                    (self.task_id, product, self.warehouse, '10'))

    def preview(self):
        return self.client.post('/materials-erp/v2/production/shortage', data={'csrf_token':'csrf','task_id':self.task_id})

    def save(self):
        response = self.preview()
        token = self.token(response)
        signed = self.serializer.loads(token)
        data = dict(csrf_token='csrf', task_id=self.task_id, plan_token=token, save_plan='1')
        for key, qty in signed['expected'].items():
            data.update({'quantity:'+key:qty,'tax_price:'+key:'2','tax_rate:'+key:'13'})
        return self.client.post('/materials-erp/v2/production/shortage/create', data=data), data

    def conversion(self):
        response = self.client.get('/materials-erp/v2/purchase/plans')
        self.assertEqual(response.status_code, 200)
        token = unescape(re.search(r'name="conversion_token" value="([^"]+)"', response.get_data(as_text=True))[1])
        data = dict(csrf_token='csrf', conversion_token=token, action='convert', currency='人民币')
        with connect(self.db) as db:
            rows = plan_rows(db)
        data['line_id'] = [str(row['id']) for row in rows if not row['closed'] and row['remaining']]
        for row in rows:
            key = str(row['id'])
            data.update({'quantity:'+key:str(row['remaining']), 'expected_remaining:'+key:str(row['remaining']),
                'supplier_id:'+key:str(row['supplier_id']), 'tax_price:'+key:'2', 'tax_rate:'+key:'13'})
        return data

    def convert(self, data):
        return self.client.post('/materials-erp/v2/purchase/plans', data=data)

    def test_plan_first_then_groups_by_supplier_with_auto_numbers_and_snapshots(self):
        before = stock_balance(self.db, self.raw, self.warehouse)
        self.assertIn('生成采购计划单', self.preview().get_data(as_text=True))
        response, _ = self.save()
        self.assertEqual(response.status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 0)
            self.assertRegex(db.execute('SELECT plan_no FROM erp_procurement_plans_v2').fetchone()[0], r'^CGJH-\d{8}-\d{5}$')
        self.assertTrue(all(row['pending']==0 for row in shortage_plan(self.db, [self.task_id])))
        data = self.conversion()
        response = self.convert(data)
        self.assertEqual(response.status_code, 302)
        result = self.client.get(response.location)
        self.assertIn('已生成 2 张采购订单', result.get_data(as_text=True))
        with connect(self.db) as db:
            orders = db.execute('SELECT * FROM erp_purchase_orders_v2 ORDER BY id').fetchall()
            self.assertEqual([o['supplier_id'] for o in orders], [self.supplier,self.second_supplier])
            self.assertEqual([decode(o['contract_json'])['supplier_contact'] for o in orders], ['联系人甲','联系人乙'])
            self.assertEqual(int(orders[1]['order_no'].split('-')[-1]), int(orders[0]['order_no'].split('-')[-1])+1)
            self.assertTrue(all(re.fullmatch(r'CGDD-\d{8}-\d{5}', o['order_no']) for o in orders))
            self.assertEqual([r[0] for r in db.execute('SELECT COUNT(*) FROM erp_purchase_lines_v2 GROUP BY order_id ORDER BY order_id')], [2,1])
            self.assertTrue(all(row['remaining']==0 for row in plan_rows(db)))
            self.assertTrue(all(row['status']=='未审核' for row in orders))
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse), before)
        self.assertEqual(self.convert(data).status_code, 400)

    def test_plan_replay_and_new_preview_cannot_duplicate_pending_plans(self):
        _, data = self.save()
        self.assertEqual(self.client.post('/materials-erp/v2/production/shortage/create',data=data).status_code, 400)
        response, _ = self.save()
        self.assertEqual(response.status_code, 400)
        self.assertIn('已有未转计划', self.preview().get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_procurement_plans_v2').fetchone()[0], 1)

    def test_partial_selection_and_partial_quantity_then_reopen_deleted_order(self):
        self.save()
        data = self.conversion()
        key = data['line_id'][0]
        data['line_id'] = [key]
        data['quantity:'+key] = '5'
        self.assertEqual(self.convert(data).status_code, 302)
        with connect(self.db) as db:
            row = next(row for row in plan_rows(db) if str(row['id'])==key)
            self.assertEqual(row['state'], '部分转采购')
            order_id = next(iter(row['orders']))
        # A new form with stale remaining cannot buy the same portion again.
        fresh = self.conversion()
        fresh['line_id'] = [key]
        fresh['expected_remaining:'+key] = data['expected_remaining:'+key]
        self.assertEqual(self.convert(fresh).status_code, 400)
        delete_purchase_draft(self.db, order_id, expected_revision=0, actor_id=1)
        with connect(self.db) as db:
            row = next(row for row in plan_rows(db) if str(row['id'])==key)
            self.assertEqual(row['converted'], 0)
            self.assertEqual(row['state'], '待采购')

    def test_missing_supplier_and_invalid_second_group_roll_back_all(self):
        self.save()
        data = self.conversion()
        data['supplier_id:'+data['line_id'][1]] = ''
        self.assertEqual(self.convert(data).status_code, 400)
        data = self.conversion()
        data['tax_rate:'+data['line_id'][1]] = '101'
        self.assertEqual(self.convert(data).status_code, 400)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_plan_commits_v2').fetchone()[0], 1)
        data['tax_rate:'+data['line_id'][1]] = '13'
        self.assertEqual(self.convert(data).status_code, 302)

    def test_close_remaining_does_not_create_orders_and_allows_new_plan(self):
        self.save()
        data = self.conversion()
        data['action'] = 'close'
        self.assertEqual(self.convert(data).status_code, 302)
        self.assertIn('暂无待处理计划', self.client.get('/materials-erp/v2/purchase/plans').get_data(as_text=True))
        response, _ = self.save()
        self.assertEqual(response.status_code, 302)

    def test_permissions_csrf_and_actor_binding(self):
        self.save()
        data = self.conversion()
        self.actor = 2
        self.assertEqual(self.convert(data).status_code, 403)
        self.actor = 1
        self.blocked.add(('purchase','create'))
        self.assertEqual(self.convert(data).status_code, 403)
        self.blocked.clear()
        data['csrf_token']='bad'
        self.assertEqual(self.convert(data).status_code, 403)
        self.blocked.add(('purchase','view'))
        self.assertEqual(self.client.get('/materials-erp/v2/purchase/plans').status_code,403)

    def test_changed_requirement_rejects_conversion_without_partial_orders(self):
        self.save()
        data = self.conversion()
        with connect(self.db) as db:
            db.execute('UPDATE erp_reservations_v2 SET required=? WHERE material_id=?', ('2', self.second))
        response = self.convert(data)
        self.assertEqual(response.status_code, 400)
        self.assertIn('当前缺料已变化', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 0)

    def test_purchase_edit_respects_plan_cap_and_reopens_reduced_quantity(self):
        self.save()
        self.assertEqual(self.convert(self.conversion()).status_code, 302)
        with connect(self.db) as db:
            order = db.execute('SELECT * FROM erp_purchase_orders_v2 ORDER BY id LIMIT 1').fetchone()
            lines = [dict(row) for row in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?', (order['id'],))]
        args = dict(supplier=order['supplier'], supplier_id=order['supplier_id'], currency=order['currency'],
            lines=lines, expected_ids=[str(line['id']) for line in lines], expected_revision=0, actor_id=1)
        lines[0]['quantity'] = '21'
        with self.assertRaisesRegex(ValueError, '超过采购计划'):
            update_purchase_order(self.db, order['id'], **args)
        lines[0]['quantity'] = '15'
        update_purchase_order(self.db, order['id'], **args)
        with connect(self.db) as db:
            row = next(row for row in plan_rows(db) if row['id'] == lines[0]['plan_line_id'])
            self.assertEqual(row['remaining'], 5)
            self.assertEqual(row['state'], '部分转采购')


if __name__ == '__main__':
    unittest.main()
