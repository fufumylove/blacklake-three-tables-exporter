import tempfile
import unittest
from pathlib import Path

from flask import Flask

from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import connect, create_sales_order
from portal_tools.materials_erp.sales_drafts import set_draft_deleted
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class ManualSalesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'ledger.db'
        self.product = add_master(self.db, 'product', code='F01', name='餐盒', unit='个', actor_id=1)
        self.denied = set()
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        options = dict(db_path=lambda:self.db, require_access=lambda *_:None, current_user_id=lambda:1,
                       csrf_token=lambda:'csrf', can_write=lambda:True,
                       can_action=lambda module,action:(module,action) not in self.denied)
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()
        self.header = dict(order_no='SO-MANUAL', order_on='2026-10-28', customer_code='C1', customer_name='客户', po_number='PO-01', currency='USD')
        self.line = dict(product_id=str(self.product), quantity='2.5', tax_price='3.21', tax_rate='13', delivery_on='2026-12-01')

    def test_atomic_manual_contract_duplicate_inactive_and_bad_line(self):
        for invalid in [dict(self.line, quantity='-1'), dict(self.line, tax_rate='101'), dict(self.line, delivery_on='bad'), dict(self.line, product_id='999')]:
            with self.assertRaises(ValueError):
                create_sales_order(self.db, header=self.header, lines=[self.line,invalid], actor_id=1)
            with connect(self.db) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM sales_orders_v2').fetchone()[0],0)
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET active=0')
        with self.assertRaisesRegex(ValueError,'停用'):
            create_sales_order(self.db, header=self.header, lines=[self.line], actor_id=1)
        with connect(self.db) as db:
            db.execute('UPDATE erp_products_v2 SET active=1')
        identifier = create_sales_order(self.db, header=self.header, lines=[self.line,dict(self.line,quantity='1')], actor_id=1)
        with self.assertRaisesRegex(ValueError,'已存在'):
            create_sales_order(self.db, header=self.header, lines=[self.line], actor_id=1)
        with connect(self.db) as db:
            rows=db.execute('SELECT * FROM sales_order_lines_v2 WHERE order_id=? ORDER BY line_no',(identifier,)).fetchall()
            self.assertEqual([(r['product_code'],r['product_name'],r['unit'],r['quantity']) for r in rows],[('F01','餐盒','个','2.5'),('F01','餐盒','个','1')])
            self.assertEqual(db.execute('SELECT action FROM sales_import_audit_v2').fetchone()[0],'手工新增')

    def test_bulk_sales_permissions_validation_and_partial_results(self):
        identifiers = [create_sales_order(self.db, header=dict(self.header, order_no=f'BULK-{i}'), lines=[self.line], actor_id=1) for i in range(3)]
        route = '/materials-erp/v2/sales/bulk'
        payload = dict(csrf_token='csrf', action='approve', order_id=[str(i) for i in identifiers],
                       **{f'revision_{i}': '0' for i in identifiers})
        self.denied.add(('sales', 'approve'))
        self.assertEqual(self.client.post(route, data=payload).status_code, 403)
        self.denied.clear()
        for change in [dict(csrf_token='bad'), dict(action='unknown'), dict(order_id=[]),
                       dict(order_id=[str(identifiers[0])] * 201),
                       dict(order_id=[str(identifiers[0])] * 2),
                       {f'revision_{identifiers[-1]}': 'invalid'}]:
            self.assertIn(self.client.post(route, data=dict(payload, **change)).status_code, (400, 403))
        with connect(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sales_orders_v2 WHERE status='已审核'").fetchone()[0], 0)
            db.execute('UPDATE sales_orders_v2 SET revision=1 WHERE id=?', (identifiers[1],))
        response = self.client.post(route, data=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['succeeded'], [identifiers[0], identifiers[2]])
        self.assertEqual(response.json['failed'], [{'id': identifiers[1], 'error': '订单已变化，请刷新后重试'}])
        # Replaying the old request cannot approve newer edits or duplicate audits.
        self.assertEqual(self.client.post(route, data=payload).json['succeeded'], [])
        reverse = dict(payload, action='reverse', order_id=[str(identifiers[0]), str(identifiers[2])],
                       **{f'revision_{i}': '1' for i in identifiers})
        self.denied.add(('sales', 'reverse'))
        self.assertEqual(self.client.post(route, data=reverse).status_code, 403)
        self.denied.clear()
        self.assertEqual(self.client.post(route, data=reverse).json['succeeded'], [identifiers[0], identifiers[2]])

    def test_bulk_delete_is_recoverable_and_respects_order_state(self):
        identifiers = [create_sales_order(self.db, header=dict(self.header, order_no=f'DEL-{i}'), lines=[self.line, self.line], actor_id=1) for i in range(2)]
        self.client.post(f'/materials-erp/v2/sales/{identifiers[1]}/approval', data=dict(csrf_token='csrf', action='审核'))
        data = dict(csrf_token='csrf', action='delete', order_id=[str(i) for i in identifiers],
                    **{f'revision_{i}': '0' for i in identifiers})
        self.denied.add(('sales', 'create'))
        self.assertEqual(self.client.post('/materials-erp/v2/sales/bulk', data=data).status_code, 403)
        self.denied.clear()
        report = self.client.post('/materials-erp/v2/sales/bulk', data=data).json
        self.assertEqual(report['succeeded'], [identifiers[0]])
        self.assertEqual(report['failed'][0]['id'], identifiers[1])
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT deleted FROM sales_orders_v2 ORDER BY id').fetchall()[0][0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM sales_order_lines_v2').fetchone()[0], 4)
        set_draft_deleted(self.db, identifiers[0], deleted=False, expected_revision=1, actor_id=1)
        self.assertIn('全选本页', self.client.get('/materials-erp/v2/sales').get_data(as_text=True))

    def test_list_delete_whole_order_retains_filters_and_can_restore(self):
        from html.parser import HTMLParser
        from urllib.parse import urlparse, parse_qs
        identifier = create_sales_order(self.db, header=self.header, lines=[self.line, self.line], actor_id=1)
        listing = '/materials-erp/v2/sales'
        page = self.client.get(listing + '?q=SO-MANUAL&status=未审核&page_size=100').get_data(as_text=True)
        self.assertIn('data-ledger-action="delete"', page)
        class DeleteFormParser(HTMLParser):
            active = False
            action = None
            def __init__(self):
                super().__init__()
                self.data = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'form':
                    self.active = attrs.get('id') == f'ledger-delete-{identifier}'
                    if self.active:
                        self.action = attrs['action']
                if self.active and tag == 'input':
                    self.data[attrs['name']] = attrs['value']
            def handle_endtag(self, tag):
                if tag == 'form':
                    self.active = False
        form = DeleteFormParser()
        form.feed(page)
        self.assertIsNotNone(form.action)
        response = self.client.post(form.action, data=form.data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response.location).path, listing)
        self.assertEqual(parse_qs(urlparse(response.location).query)['q'], ['SO-MANUAL'])
        self.assertEqual(parse_qs(urlparse(response.location).query)['page_size'], ['100'])
        self.assertNotIn(f'data-document="{identifier}"', self.client.get(response.location).get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT deleted,revision FROM sales_orders_v2').fetchone()[:], (1, 1))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sales_order_lines_v2').fetchone()[0], 2)
        restored = self.client.post(form.action, data=dict(csrf_token='csrf', revision='1', action='restore'))
        self.assertEqual(restored.status_code, 302)
        self.assertIn(f'data-document="{identifier}"', self.client.get(listing).get_data(as_text=True))

    def test_list_delete_rejects_permissions_csrf_stale_and_approved(self):
        identifier = create_sales_order(self.db, header=self.header, lines=[self.line], actor_id=1)
        url = f'/materials-erp/v2/sales/{identifier}/draft-state'
        data = dict(csrf_token='csrf', revision='0', action='delete', return_list='1')
        self.denied.add(('sales', 'create'))
        self.assertNotIn('data-ledger-action="delete"', self.client.get('/materials-erp/v2/sales').get_data(as_text=True))
        self.assertEqual(self.client.post(url, data=data).status_code, 403)
        self.denied.clear()
        for changes, code in [(dict(csrf_token='wrong'), 403), (dict(revision='99'), 409), (dict(page_size='invalid'), 400)]:
            self.assertEqual(self.client.post(url, data=dict(data, **changes)).status_code, code)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT deleted,revision FROM sales_orders_v2').fetchone()[:], (0, 0))
            db.execute("UPDATE sales_orders_v2 SET status='已审核'")
        self.assertEqual(self.client.post(url, data=data).status_code, 409)
        self.assertNotIn(f'id="ledger-delete-{identifier}"', self.client.get('/materials-erp/v2/sales').get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT deleted FROM sales_orders_v2').fetchone()[0], 0)

    def test_web_preserves_error_form_and_uses_shared_detail_approval(self):
        url='/materials-erp/v2/sales/new'
        self.assertEqual(self.client.get(url).status_code,200)
        form=dict(self.header,**self.line,csrf_token='csrf')
        response=self.client.post(url,data=dict(form,quantity='0'))
        self.assertEqual(response.status_code,409)
        self.assertIn('PO-01',response.get_data(as_text=True))
        self.assertIn('填写内容已保留',response.get_data(as_text=True))
        response=self.client.post(url,data=form)
        self.assertEqual(response.status_code,302)
        detail=response.location
        self.assertIn('8.03 USD',self.client.get(detail).get_data(as_text=True))
        approved=self.client.post(detail+'/approval',data={'csrf_token':'csrf','action':'审核','return_detail':'1'})
        self.assertEqual(approved.location,detail)
        page=self.client.get(detail).get_data(as_text=True)
        self.assertIn('生成销售出库单',page)
        self.assertIn('生成生产任务',page)

    def test_manual_entry_permissions_csrf_and_misaligned_columns(self):
        url='/materials-erp/v2/sales/new'
        form=dict(self.header,**self.line,csrf_token='csrf')
        for denied in [('sales','view'),('sales','create')]:
            self.denied.add(denied)
            self.assertEqual(self.client.get(url).status_code,403)
            self.assertEqual(self.client.post(url,data=form).status_code,403)
            self.denied.clear()
        self.assertEqual(self.client.post(url,data=dict(form,csrf_token='wrong')).status_code,403)
        self.assertEqual(self.client.post(url,data=dict(form,quantity=['1','2'])).status_code,400)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM sales_orders_v2').fetchone()[0],0)

    def test_detail_failure_retains_all_inputs_and_correction_is_atomic(self):
        identifier = create_sales_order(self.db, header=self.header, lines=[self.line, self.line], actor_id=1)
        url = f'/materials-erp/v2/sales/{identifier}'
        with connect(self.db) as db:
            original = [dict(row) for row in db.execute('SELECT * FROM sales_order_lines_v2 ORDER BY line_no')]
        keys = [str(row['id']) for row in original]
        form = dict(self.header, csrf_token='csrf', edit_details='1', revision='0', line_id=keys,
                    remove=keys[1], po_number='PO-RETAIN', notes='修改尚未保存')
        for row in original:
            for field in ('product_code', 'product_name', 'unit', 'quantity', 'tax_price', 'tax_rate', 'delivery_on'):
                form[f'{field}:{row["id"]}'] = row[field]
        for field, value in dict(product_code='NEW-01', product_name='新增商品', unit='个', quantity='3',
                                 tax_price='5.50', tax_rate='0', delivery_on='2026-12-20').items():
            form[field + ':new1'] = value
        form['quantity:' + keys[0]] = '错误数量'
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 409)
        page = response.get_data(as_text=True)
        for value in ('PO-RETAIN', '修改尚未保存', '错误数量', 'NEW-01', '新增商品', 'data-has-submitted="1"'):
            self.assertIn(value, page)
        self.assertIn(f'value="{keys[1]}" aria-label="删除第 2 行" checked', page)
        with connect(self.db) as db:
            self.assertEqual([dict(row) for row in db.execute('SELECT * FROM sales_order_lines_v2 ORDER BY line_no')], original)
            self.assertEqual(db.execute('SELECT po_number,revision FROM sales_orders_v2').fetchone()[:], ('PO-01', 0))
        form['quantity:' + keys[0]] = '4.125'
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT po_number,revision FROM sales_orders_v2').fetchone()[:], ('PO-RETAIN', 1))
            rows = db.execute('SELECT product_code,quantity FROM sales_order_lines_v2 ORDER BY line_no').fetchall()
            self.assertEqual([tuple(row) for row in rows], [('F01', '4.125'), ('NEW-01', '3')])

    def test_stale_detail_keeps_original_revision_and_approved_is_readonly(self):
        identifier = create_sales_order(self.db, header=self.header, lines=[self.line], actor_id=1)
        url = f'/materials-erp/v2/sales/{identifier}'
        with connect(self.db) as db:
            row = dict(db.execute('SELECT * FROM sales_order_lines_v2').fetchone())
            db.execute("UPDATE sales_orders_v2 SET revision=1,po_number='LATEST'")
        form = dict(self.header, csrf_token='csrf', edit_details='1', revision='0', line_id=str(row['id']))
        for field in ('product_code', 'product_name', 'unit', 'quantity', 'tax_price', 'tax_rate', 'delivery_on'):
            form[f'{field}:{row["id"]}'] = row[field]
        for _ in range(2):
            response = self.client.post(url, data=form)
            self.assertEqual(response.status_code, 409)
            self.assertIn('name="revision" value="0"', response.get_data(as_text=True))
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT po_number,revision FROM sales_orders_v2').fetchone()[:], ('LATEST', 1))
        self.client.post(url + '/approval', data=dict(csrf_token='csrf', action='审核'))
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 409)
        page = response.get_data(as_text=True)
        self.assertIn('<fieldset disabled>', page)
        self.assertNotIn('删除订单草稿', page)

    def test_delete_restore_retains_lines_blocks_writes_and_checks_revision(self):
        identifier = create_sales_order(self.db,header=self.header,lines=[self.line],actor_id=1)
        url=f'/materials-erp/v2/sales/{identifier}'
        state=url+'/draft-state'
        with connect(self.db) as db:
            original_line=db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0]
        self.assertEqual(self.client.post(state,data={'csrf_token':'bad','revision':'0','action':'delete'}).status_code,403)
        self.assertEqual(self.client.post(state,data={'csrf_token':'csrf','revision':'1','action':'delete'}).status_code,409)
        self.denied.add(('sales','create'))
        self.assertEqual(self.client.post(state,data={'csrf_token':'csrf','revision':'0','action':'delete'}).status_code,403)
        self.denied.clear()
        response=self.client.post(state,data={'csrf_token':'csrf','revision':'0','action':'delete'})
        self.assertEqual(response.status_code,302)
        self.assertIn('SO-MANUAL',self.client.get(response.location).get_data(as_text=True))
        self.assertNotIn('SO-MANUAL',self.client.get('/materials-erp/v2/sales').get_data(as_text=True))
        self.assertEqual(self.client.get(url).status_code,404)
        self.assertEqual(self.client.get(f'/materials-erp/v2/print/sales/{identifier}').status_code,404)
        self.assertEqual(self.client.post(url+'/approval',data={'csrf_token':'csrf','action':'审核'}).status_code,409)
        with self.assertRaisesRegex(ValueError,'已存在'):
            create_sales_order(self.db,header=self.header,lines=[self.line],actor_id=1)
        response=self.client.post(state,data={'csrf_token':'csrf','revision':'1','action':'restore'})
        self.assertEqual(response.location,url)
        self.assertEqual(self.client.get(url).status_code,200)
        with connect(self.db) as db:
            self.assertEqual(db.execute('SELECT id FROM sales_order_lines_v2').fetchone()[0],original_line)
        self.client.post(url+'/approval',data={'csrf_token':'csrf','action':'审核'})
        with self.assertRaisesRegex(ValueError,'未审核'):
            set_draft_deleted(self.db,identifier,deleted=True,expected_revision=3,actor_id=1)


if __name__ == '__main__':
    unittest.main()
