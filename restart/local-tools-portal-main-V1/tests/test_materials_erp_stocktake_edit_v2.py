import unittest
from pathlib import Path
from flask import Flask

from tests import test_materials_erp_inventory_v2 as fixtures
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.inventory_store import approve_inventory_doc, stock_balance
from portal_tools.materials_erp.stocktake_store import (
    create_stocktake, update_stocktake, change_stocktake_draft, set_stocktake_approval,
)
from portal_tools.materials_erp.operations_web import register_operations_v2


class StocktakeEditTest(unittest.TestCase):
    setUp = fixtures.InventoryWorkflowTest.setUp
    doc = fixtures.InventoryWorkflowTest.doc

    def line(self, counted='0', product=None):
        return dict(product_id=product or self.raw, warehouse_id=self.warehouse,
                    location_id=self.location, counted=counted)

    def state(self, identifier):
        with connect(self.db) as db:
            return dict(db.execute('SELECT * FROM erp_stocktakes_v2 WHERE id=?', (identifier,)).fetchone())

    def rows(self, identifier):
        with connect(self.db) as db:
            return [dict(r) for r in db.execute('SELECT * FROM erp_stocktake_lines_v2 WHERE stocktake_id=? ORDER BY id', (identifier,))]

    def edit(self, identifier, lines, revision=0):
        update_stocktake(self.db, identifier, doc_no='COUNT-EDIT', lines=lines,
                         expected_revision=revision, actor_id=1)

    def action(self, identifier, action, revision):
        change_stocktake_draft(self.db, identifier, action=action, reason='测试原因',
                              expected_revision=revision, actor_id=1)

    def test_edit_keeps_snapshot_and_requires_explicit_recount_after_stock_change(self):
        receipt = self.doc('IN', '其他入库', self.raw, '10')
        approve_inventory_doc(self.db, receipt, 1)
        identifier = create_stocktake(self.db, doc_no='C', lines=[self.line('9')], actor_id=1)
        receipt = self.doc('IN2', '其他入库', self.raw, '2')
        approve_inventory_doc(self.db, receipt, 1)
        self.edit(identifier, [self.line('11'), self.line('3', self.finish)])
        self.assertEqual([r['snapshot'] for r in self.rows(identifier)], ['10','0'])
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],12)
        with self.assertRaisesRegex(ValueError, '库存已变化'):
            set_stocktake_approval(self.db, identifier, approve=True, actor_id=1)
        self.action(identifier, '重新取账面数', 1)
        self.assertEqual([r['counted'] for r in self.rows(identifier)], ['11','3'])
        self.assertEqual(self.rows(identifier)[0]['snapshot'], '12')
        with self.assertRaisesRegex(ValueError, '已变化'):
            set_stocktake_approval(self.db, identifier, approve=True, expected_revision=1, actor_id=1)
        set_stocktake_approval(self.db, identifier, approve=True, expected_revision=2, actor_id=1)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],11)
        self.assertEqual(stock_balance(self.db,self.finish,self.warehouse)['actual'],3)
        with self.assertRaisesRegex(ValueError, '状态'):
            self.edit(identifier, [self.line('4')],3)
        set_stocktake_approval(self.db, identifier, approve=False, expected_revision=3, actor_id=1)
        self.edit(identifier, [self.line('8')],4)
        set_stocktake_approval(self.db, identifier, approve=True, expected_revision=5, actor_id=1)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],8)
        self.assertEqual(stock_balance(self.db,self.finish,self.warehouse)['actual'],0)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_stocktake_docs_v2 WHERE stocktake_id=?',(identifier,)).fetchone()[0],3)

    def test_draft_trash_is_recoverable_and_never_changes_stock(self):
        identifier = create_stocktake(self.db, doc_no='C', lines=[self.line('5')], actor_id=1)
        with self.assertRaisesRegex(ValueError,'操作原因'):
            change_stocktake_draft(self.db,identifier,action='删除',reason='',expected_revision=0,actor_id=1)
        self.action(identifier, '删除', 0)
        with self.assertRaisesRegex(ValueError,'状态'):
            set_stocktake_approval(self.db,identifier,approve=True,actor_id=1)
        with self.assertRaisesRegex(ValueError,'已变化'):
            self.action(identifier, '恢复', 0)
        self.action(identifier, '恢复', 1)
        self.assertEqual(self.state(identifier)['status'],'未审核')
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)
        set_stocktake_approval(self.db,identifier,approve=True,actor_id=1)
        with self.assertRaisesRegex(ValueError,'状态'):
            self.action(identifier,'删除',3)
        set_stocktake_approval(self.db,identifier,approve=False,actor_id=1)
        self.action(identifier,'删除',4)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)
        self.assertEqual(len(self.rows(identifier)),1)

    def test_invalid_edits_rollback_and_disabled_master_cannot_approve(self):
        identifier = create_stocktake(self.db,doc_no='C',lines=[self.line('2')],actor_id=1)
        original = self.rows(identifier)
        for rows in ([],[self.line('4'),self.line('5')],[self.line('-1')],[self.line('3',99999)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.edit(identifier,rows)
            self.assertEqual(self.rows(identifier),original)
            self.assertEqual(self.state(identifier)['revision'],0)
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET active=0 WHERE id=?',(self.raw,))
        with self.assertRaisesRegex(ValueError,'停用'):
            set_stocktake_approval(self.db,identifier,approve=True,actor_id=1)
        self.assertEqual(stock_balance(self.db,self.raw,self.warehouse)['actual'],0)

    def test_http_edit_errors_permissions_trash_and_print(self):
        app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        app.secret_key='test'
        allowed={'view','create','approve','reverse','print'}
        app.add_url_rule('/sales',endpoint='materials_erp_sales_v2',view_func=lambda:'')
        register_operations_v2(app,db_path=lambda:self.db,require_access=lambda *_:None,
                              current_user_id=lambda:1,csrf_token=lambda:'csrf',can_write=lambda:True,
                              can_action=lambda module,action:action in allowed)
        client=app.test_client()
        identifier=create_stocktake(self.db,doc_no='COUNT-HTTP',lines=[self.line('2')],actor_id=1)
        url=f'/materials-erp/v2/inventory/stocktake/{identifier}'
        self.assertEqual(client.get(url).status_code,200)
        payload={'csrf_token':'csrf','revision':'0','action':'保存','doc_no':'COUNT-HTTP',
                 'product_id':str(self.raw),'location_id':str(self.location),'counted':'-2'}
        response=client.post(url,data=payload)
        self.assertEqual(response.status_code,400)
        self.assertIn('value="-2"',response.get_data(as_text=True))
        payload['counted']='0'
        allowed.remove('create')
        self.assertEqual(client.post(url,data=payload).status_code,403)
        allowed.add('create')
        payload['csrf_token']='bad'
        self.assertEqual(client.post(url,data=payload).status_code,403)
        payload['csrf_token']='csrf'
        self.assertEqual(client.post(url,data=payload).status_code,302)
        response=client.post(url,data=payload)
        self.assertEqual(response.status_code,400)
        self.assertIn('name="revision" value="0"',response.get_data(as_text=True))
        form={'csrf_token':'csrf','revision':'1','action':'删除','reason':'测试删除'}
        self.assertEqual(client.post(url,data=form).status_code,302)
        self.assertNotIn('COUNT-HTTP',client.get('/materials-erp/v2/inventory?kind=物料清点').get_data(as_text=True))
        self.assertIn('COUNT-HTTP',client.get('/materials-erp/v2/inventory?kind=物料清点&trash=1').get_data(as_text=True))
        self.assertEqual(client.get(f'/materials-erp/v2/print/stocktake/{identifier}').status_code,404)
        form.update(revision='2',action='恢复')
        self.assertEqual(client.post(url,data=form).status_code,302)
        allowed.remove('approve')
        form.update(revision='3',action='审核')
        self.assertEqual(client.post(url,data=form).status_code,403)
        allowed.remove('view')
        self.assertEqual(client.get(url).status_code,403)

    def test_adjustments_link_back_after_reverse_and_reapproval_without_edit_actions(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda: '')
        register_operations_v2(app, db_path=lambda: self.db, require_access=lambda *_: None,
            current_user_id=lambda: 1, csrf_token=lambda: 'csrf', can_write=lambda: True)
        client = app.test_client()
        identifier = create_stocktake(self.db, doc_no='COUNT-<trace>', lines=[self.line('2.125')], actor_id=1)
        url = f'/materials-erp/v2/inventory/stocktake/{identifier}'
        set_stocktake_approval(self.db, identifier, approve=True, actor_id=1)
        set_stocktake_approval(self.db, identifier, approve=False, actor_id=1)
        set_stocktake_approval(self.db, identifier, approve=True, actor_id=1)
        with connect(self.db) as db:
            adjustments = db.execute('SELECT doc_id FROM erp_stocktake_docs_v2 WHERE stocktake_id=? ORDER BY doc_id', (identifier,)).fetchall()
        self.assertEqual(len(adjustments), 2)
        page = client.get(url).get_data(as_text=True)
        self.assertIn('已撤销（盘点反审核）', page)
        self.assertIn('class="numeric">2.125', page)
        for row in adjustments:
            target = f'/materials-erp/v2/inventory/document/{row[0]}'
            self.assertIn(f'href="{target}"', page)
            response = client.get(target)
            self.assertEqual(response.status_code, 200)
            detail = response.get_data(as_text=True)
            self.assertIn(f'href="{url}">COUNT-&lt;trace&gt;</a>', detail)
            self.assertNotIn('data-inventory-action', detail)
            self.assertNotIn('id="inventory-editor"', detail)
            self.assertNotIn('草稿回收站', detail)
        self.assertIn('此调整记录已随盘点反审核撤销', client.get(
            f'/materials-erp/v2/inventory/document/{adjustments[0][0]}').get_data(as_text=True))
        normal = self.doc('NORMAL', '其他入库', self.raw, '1')
        self.assertNotIn('此单据由盘点单', client.get(
            f'/materials-erp/v2/inventory/document/{normal}').get_data(as_text=True))
        self.assertEqual(stock_balance(self.db, self.raw, self.warehouse)['actual'], 2.125)
