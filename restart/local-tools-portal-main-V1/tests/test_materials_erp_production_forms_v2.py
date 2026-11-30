import unittest
import re
from pathlib import Path

from flask import Flask
from tests import test_materials_erp_inventory_v2 as fixtures
from portal_tools.materials_erp.inventory_store import (
    add_master, create_bom, approve_bom, reverse_task, stock_balance,
    approve_inventory_doc, reverse_inventory_doc,
)
from portal_tools.materials_erp.operations_web import register_operations_v2
from portal_tools.materials_erp.sales_store import connect


class ProductionFormsTest(unittest.TestCase):
    task = fixtures.InventoryWorkflowTest.task
    doc = fixtures.InventoryWorkflowTest.doc

    def setUp(self):
        fixtures.InventoryWorkflowTest.setUp(self)
        self.blocked = set()
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda: self.db, require_access=lambda *_: None,
                               current_user_id=lambda: 1, csrf_token=lambda: 'csrf', can_write=lambda: True,
                               can_action=lambda module, action: (module, action) not in self.blocked)
        self.client = app.test_client()

    def test_bom_detail_approval_respects_permissions_csrf_and_reference_rules(self):
        bom = create_bom(self.db, product_id=self.finish, version='DETAIL',
                         lines=[dict(material_id=self.raw, usage='2')], actor_id=1)
        url = f'/materials-erp/v2/production/bom/{bom}'
        self.assertIn('>审核 BOM</button>', self.client.get(url).get_data(as_text=True))
        self.blocked.add(('production', 'approve'))
        self.assertNotIn('>审核 BOM</button>', self.client.get(url).get_data(as_text=True))
        self.assertEqual(self.client.post(url, data=dict(csrf_token='csrf', action='审核')).status_code, 403)
        self.blocked.clear()
        self.assertEqual(self.client.post(url, data=dict(csrf_token='bad', action='审核')).status_code, 403)
        response = self.client.post(url, data=dict(csrf_token='csrf', action='审核'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith(url))
        self.assertIn('>反审核 BOM</button>', self.client.get(url).get_data(as_text=True))
        self.blocked.add(('production', 'reverse'))
        self.assertNotIn('>反审核 BOM</button>', self.client.get(url).get_data(as_text=True))
        self.assertEqual(self.client.post(url, data=dict(csrf_token='csrf', action='反审核')).status_code, 403)
        self.blocked.clear()
        self.assertEqual(self.client.post(url, data=dict(csrf_token='csrf', action='反审核')).status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status FROM erp_boms_v2 WHERE id=?', (bom,)).fetchone()[0], '未审核')
        task, _ = self.task()
        with connect(self.db) as db:
            used = db.execute('SELECT bom_id FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone()[0]
        response = self.client.post(f'/materials-erp/v2/production/bom/{used}', data=dict(csrf_token='csrf', action='反审核'))
        self.assertEqual(response.status_code, 400)
        self.assertIn('role="alert"', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status FROM erp_boms_v2 WHERE id=?', (used,)).fetchone()[0], '已审核')

    def test_bom_error_preserves_all_rows_removals_and_revision(self):
        second = add_master(self.db, 'product', code='M02', name='第二原料', unit='个', actor_id=1)
        bom = create_bom(self.db, product_id=self.finish, version='V1',
                         lines=[dict(material_id=self.raw, usage='2'), dict(material_id=second, usage='1')], actor_id=1)
        url = f'/materials-erp/v2/production/bom/{bom}'
        form = dict(csrf_token='csrf', revision='0', version='<script>保留版本</script>',
                    material_id=[str(self.raw), str(second), str(second)], usage=['无效数量', '1', '3'], remove=['1'])
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for marker in ['value="无效数量"', '&lt;script&gt;保留版本&lt;/script&gt;', 'data-has-submitted="1"',
                       'value="1" aria-label="删除第 2 行" checked', 'value="3"', 'name="revision" value="0"']:
            self.assertIn(marker, page)
        self.assertNotIn('<script>保留版本</script>', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT version,revision FROM erp_boms_v2 WHERE id=?', (bom,)).fetchone()[:], ('V1', 0))
            self.assertEqual([row[0] for row in db.execute('SELECT usage FROM erp_bom_lines_v2 WHERE bom_id=? ORDER BY id', (bom,))], ['2', '1'])
        form.update(version='V2', usage=['2.5', '1', '3'])
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('BOM 已变化', page)
        self.assertIn('name="revision" value="0"', page)
        approve_bom(self.db, bom, 1)
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('<fieldset disabled>', page)
        self.assertNotIn('>保存 BOM</button>', page)
        self.assertIn('value="2.5"', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status,revision FROM erp_boms_v2 WHERE id=?', (bom,)).fetchone()[:], ('已审核', 2))
        # Historical approved material names remain visible even if the master later becomes inactive.
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET active=0 WHERE id=?', (second,))
        self.assertIn('<td>M02</td><td class="erp-document-text-cell">第二原料</td><td>个</td>', self.client.get(url).get_data(as_text=True))
        form['csrf_token'] = 'bad'
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
        form['csrf_token'] = 'csrf'
        self.blocked.add(('production', 'create'))
        self.assertEqual(self.client.post(url, data=form).status_code, 403)

    def test_bom_readonly_uses_saved_lines_without_edit_controls(self):
        material = add_master(self.db, 'product', code='M-DISPLAY', name='<script>长物料名称</script>', unit='个', actor_id=1)
        bom = create_bom(self.db, product_id=self.finish, version='DISPLAY',
                         lines=[dict(material_id=self.raw, usage='0.125'), dict(material_id=material, usage='3')], actor_id=1)
        url = f'/materials-erp/v2/production/bom/{bom}'
        # View-only drafts and approved documents use the same readable projection.
        self.blocked.add(('production', 'create'))
        for approved in (False, True):
            if approved:
                self.blocked.clear()
                approve_bom(self.db, bom, 1)
            page = self.client.get(url).get_data(as_text=True)
            self.assertNotIn('id="bom-editor"', page)
            self.assertNotIn('name="usage"', page)
            self.assertNotIn('name="version"', page)
            self.assertNotIn('id="bom-add-line"', page)
            self.assertIn('<dt>版本</dt><dd>DISPLAY</dd>', page)
            self.assertIn('<td>M01</td><td class="erp-document-text-cell">原料</td><td>米</td><td class="numeric">0.125</td>', page)
            self.assertIn('&lt;script&gt;长物料名称&lt;/script&gt;', page)
            self.assertNotIn('<script>长物料名称</script>', page)
            self.assertIn('共 2 项物料', page)
        # A failed edit of an approved BOM still preserves the submitted fields.
        response = self.client.post(url, data=dict(csrf_token='csrf', revision='1', version='INPUT-KEEP',
                                                   material_id=str(self.raw), usage='99'))
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('value="INPUT-KEEP"', page)
        self.assertIn('value="99"', page)
        self.assertIn('<fieldset disabled>', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT version,status FROM erp_boms_v2 WHERE id=?', (bom,)).fetchone()[:], ('DISPLAY', '已审核'))
            self.assertEqual([r[0] for r in db.execute('SELECT usage FROM erp_bom_lines_v2 WHERE bom_id=? ORDER BY id', (bom,))], ['0.125', '3'])

    def test_bom_incomplete_and_unavailable_rows_are_not_dropped(self):
        bom = create_bom(self.db, product_id=self.finish, version='V1', lines=[dict(material_id=self.raw, usage='2')], actor_id=1)
        url = f'/materials-erp/v2/production/bom/{bom}'
        form = dict(csrf_token='csrf', revision='0', version='KEEP', material_id=[str(self.raw), '99999'], usage=['2'])
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('BOM 明细不完整', page)
        self.assertIn('value="99999" selected data-unavailable', page)
        form.update(material_id=[str(self.raw), ''], usage=['2', '9'])
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('请为已填写用量的明细选择物料', page)
        self.assertIn('value="9"', page)
        form['remove'] = ['999']
        self.assertEqual(self.client.post(url, data=form).status_code, 400)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT revision FROM erp_boms_v2 WHERE id=?', (bom,)).fetchone()[0], 0)

    def test_task_error_recovery_recalculates_without_reserving(self):
        task, _ = self.task()
        reverse_task(self.db, task, 1)
        with connect(self.db) as db:
            before = dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone())
        url = f'/materials-erp/v2/production/task/{task}'
        form = dict(csrf_token='csrf', revision='2', task_no='KEEP-TASK', quantity='bad-quantity',
                    bom_id=str(before['bom_id']), warehouse_id=str(self.warehouse))
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for marker in ['value="KEEP-TASK"', 'value="bad-quantity"', 'name="revision" value="2"', 'data-has-submitted="1"']:
            self.assertIn(marker, page)
        with connect(self.db) as db:
            self.assertEqual(dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone()), before)
            self.assertEqual(db.execute('SELECT required FROM erp_reservations_v2 WHERE task_id=?', (task,)).fetchone()[0], '20')
        form.update(quantity='6', warehouse_id='99999')
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('value="99999" selected data-unavailable', page)
        form['warehouse_id'] = str(self.warehouse)
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT quantity,revision FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone()[:], ('6', 3))
            self.assertEqual(db.execute('SELECT required FROM erp_reservations_v2 WHERE task_id=?', (task,)).fetchone()[0], '12')
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['reserved'], 0)
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        self.assertIn('name="revision" value="2"', response.get_data(as_text=True))
        self.assertEqual(self.client.post(url, data=dict(csrf_token='csrf', action='审核')).status_code, 302)
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('<fieldset class="erp-form-grid" disabled>', page)
        self.assertNotIn('>保存并重算用料</button>', page)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['reserved'], 12)
        form['csrf_token'] = 'bad'
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
        form['csrf_token'] = 'csrf'
        self.blocked.add(('production', 'create'))
        self.assertEqual(self.client.post(url, data=form).status_code, 403)

    def test_task_material_remaining_tracks_approved_issues_and_reversal(self):
        task, _ = self.task()
        inbound = self.doc('IN-REMAINING', '其他入库', self.raw, '20')
        approve_inventory_doc(self.db, inbound, 1)
        issue = self.doc('ISSUE-REMAINING', '生产领料', self.raw, '0.100001', task)
        url = f'/materials-erp/v2/production/task/{task}'

        def quantities():
            page = self.client.get(url).get_data(as_text=True)
            material_table = page.split('aria-label="任务用料，可横向滚动"', 1)[1].split('</table>', 1)[0]
            row = re.search(r'<tbody>.*?<tr>(.*?)</tr>', material_table, re.S).group(1)
            return re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)[-3:]

        self.assertEqual(quantities(), ['20', '0', '20'])
        approve_inventory_doc(self.db, issue, 1)
        before = stock_balance(self.db, self.raw, self.warehouse)
        self.assertEqual(quantities(), ['20', '0.100001', '19.899999'])
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse), before)
        reverse_inventory_doc(self.db, issue, 1)
        self.assertEqual(quantities(), ['20', '0.000000', '20.000000'])
        page = self.client.get(url).get_data(as_text=True)
        self.assertIn('不代表缺料数量或可用库存', page)
        self.assertIn(f'href="/materials-erp/v2/inventory/document/{issue}"', page)
        self.blocked.add(('inventory', 'view'))
        page = self.client.get(url).get_data(as_text=True)
        self.assertNotIn('领料及完工单据', page)
        self.assertNotIn('ISSUE-REMAINING', page)
        self.assertEqual(quantities(), ['20', '0.000000', '20.000000'])

    def test_task_material_names_are_escaped_and_units_remain_separate(self):
        task, _ = self.task()
        second = add_master(self.db, 'product', code='M02', name='辅料', unit='个', actor_id=1)
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET name=? WHERE id=?', ('<script>原料</script>', self.raw))
            db.execute('INSERT INTO erp_reservations_v2(task_id,material_id,warehouse_id,required) VALUES(?,?,?,?)',
                       (task, second, self.warehouse, '3'))
        page = self.client.get(f'/materials-erp/v2/production/task/{task}').get_data(as_text=True)
        self.assertIn('&lt;script&gt;原料&lt;/script&gt;', page)
        self.assertNotIn('<script>原料</script>', page)
        table = page.split('aria-label="任务用料，可横向滚动"', 1)[1].split('</table>', 1)[0]
        self.assertIn('<td>米</td>', table)
        self.assertIn('<td>个</td>', table)
        self.assertNotIn('合计', table)
        self.assertIn('暂无领料或完工单据', page)

    def test_task_state_error_preserves_reason_and_downstream_links(self):
        task, _ = self.task()
        doc = self.doc('ISSUE-LINK', '生产领料', self.raw, '1', task)
        url = f'/materials-erp/v2/production/task/{task}'
        response = self.client.post(url, data=dict(csrf_token='csrf', revision='1', action='取消', reason='<script>取消原因</script>'))
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('关联单据', page)
        self.assertIn('value="&lt;script&gt;取消原因&lt;/script&gt;"', page)
        self.assertNotIn('<script>取消原因</script>', page)
        self.assertIn('<details open><summary>任务取消', page)
        self.assertIn(f'href="/materials-erp/v2/inventory/document/{doc}"', page)
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['reserved'], 20)
        self.blocked.add(('inventory', 'view'))
        self.assertNotIn(f'href="/materials-erp/v2/inventory/document/{doc}"', self.client.get(url).get_data(as_text=True))

    def test_new_bom_retains_invalid_and_incomplete_entries_then_saves(self):
        url = '/materials-erp/v2/production?view=bom'
        form = dict(csrf_token='csrf', action='新建BOM', product_id=str(self.finish),
                    version='<版本>', material_id=[str(self.raw), str(self.raw), ''], usage=['2', '错误', ''])
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for marker in ['class="erp-create-page"', 'value="&lt;版本&gt;"', 'value="错误"', 'data-entry-lines', 'data-add-entry-line']:
            self.assertIn(marker, page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_boms_v2').fetchone()[0], 0)
        form.update(material_id=[str(self.raw), '99999'], usage=['2'])
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('BOM 明细不完整', page)
        self.assertIn('value="99999" selected data-unavailable', page)
        form.update(material_id=[str(self.raw), ''], usage=['2', '9'])
        page = self.client.post('/materials-erp/v2/production', data=form).get_data(as_text=True)
        self.assertIn('请为已填写用量的明细选择物料', page)
        self.assertIn('value="9"', page)
        self.assertIn('action="/materials-erp/v2/production?view=bom"', page)
        form.update(version='新版本', material_id=[str(self.raw), ''], usage=['2.5', ''])
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT status,version FROM erp_boms_v2').fetchone()[:], ('未审核', '新版本'))
            self.assertEqual(db.execute('SELECT usage FROM erp_bom_lines_v2').fetchone()[0], '2.5')
        duplicate = self.client.post(url, data=form)
        self.assertEqual(duplicate.status_code, 409)
        self.assertIn('value="新版本"', duplicate.get_data(as_text=True))
        form.update(material_id=[str(self.raw)] * 501, usage=['1'] * 501)
        self.assertEqual(self.client.post(url, data=form).status_code, 400)
        form['csrf_token'] = 'bad'
        self.assertEqual(self.client.post(url, data=form).status_code, 403)

    def test_new_task_preserves_selections_and_quantity_without_partial_write(self):
        task, _ = self.task()
        reverse_task(self.db, task, 1)
        with connect(self.db) as db:
            source = dict(db.execute('SELECT * FROM erp_production_tasks_v2 WHERE id=?', (task,)).fetchone())
        from portal_tools.materials_erp.inventory_store import update_task
        update_task(self.db, task, task_no='P1', bom_id=source['bom_id'], warehouse_id=self.warehouse,
                    task_quantity='6', expected_revision=2, actor_id=1)
        url = '/materials-erp/v2/production?view=tasks'
        form = dict(csrf_token='csrf', action='新建任务', task_no='新任务', quantity='错误数量',
                    sales_line_id=str(source['sales_line_id']), bom_id=str(source['bom_id']), warehouse_id=str(self.warehouse))
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        for marker in ['class="erp-create-page"', 'value="新任务"', 'value="错误数量"', 'F01 成品 / 1', 'SO1 / F01 / 10']:
            self.assertIn(marker, page)
        form.update(quantity='5')
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('生产任务数量超过销售订单数量', page)
        self.assertIn('value="5"', page)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM erp_production_tasks_v2').fetchone()[0], 1)
        form.update(quantity='4', warehouse_id='99999')
        page = self.client.post(url, data=form).get_data(as_text=True)
        self.assertIn('value="99999" selected data-unavailable', page)
        form['warehouse_id'] = str(self.warehouse)
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        with connect(self.db) as db:
            created = db.execute('SELECT id,quantity,status FROM erp_production_tasks_v2 WHERE task_no=?', ('新任务',)).fetchone()
            self.assertEqual(created[1:], ('4', '未审核'))
            self.assertEqual(db.execute('SELECT required FROM erp_reservations_v2 WHERE task_id=?', (created[0],)).fetchone()[0], '8')
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['reserved'], 0)
        self.blocked.add(('production', 'create'))
        self.assertEqual(self.client.post(url, data=form).status_code, 403)
