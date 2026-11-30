"""Variable-length detail edits must retain rows and commit the entire order atomically."""
import tempfile
import unittest
from pathlib import Path

from flask import Flask
from werkzeug.datastructures import MultiDict

from portal_tools.materials_erp.inventory_store import add_master
from portal_tools.materials_erp.sales_store import connect, create_sales_order
from portal_tools.materials_erp.purchase_store import create_purchase_order
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class DetailRowsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'ledger.db'
        self.product = add_master(self.path, 'product', code='ROW-P', name='行测试商品', unit='个', actor_id=1)
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        options = dict(db_path=lambda: self.path, require_access=lambda *_: None, current_user_id=lambda: 1,
                       csrf_token=lambda: 'csrf', can_write=lambda: True)
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        self.client = app.test_client()

    def order(self, kind):
        header = dict(order_no=kind, order_on='2026-10-29', customer_code='C', customer_name='客户', currency='USD')
        if kind == 'sales':
            identifier = create_sales_order(self.path, header=header, actor_id=1,
                lines=[dict(product_id=self.product, quantity='2', tax_price='3', tax_rate='0', delivery_on='2026-12-01')])
            table, parent = 'sales_order_lines_v2', 'sales_orders_v2'
        else:
            identifier = create_purchase_order(self.path, order_no=kind, supplier='供应商', currency='USD', actor_id=1,
                lines=[dict(product_id=self.product, quantity='2', tax_price='3', tax_rate='0')])
            table, parent = 'erp_purchase_lines_v2', 'erp_purchase_orders_v2'
        with connect(self.path) as db:
            original = dict(db.execute(f'SELECT * FROM {table} WHERE order_id=?', (identifier,)).fetchone())
        form = dict(header, supplier='供应商', csrf_token='csrf', revision='0', edit_details='1', line_id=str(original['id']))
        fields = ('product_code','product_name','unit','quantity','tax_price','tax_rate','delivery_on') if kind == 'sales' else ('product_id','quantity','tax_price','tax_rate')
        form.update({f'{f}:{original["id"]}': str(original[f]) for f in fields})
        return f'/materials-erp/v2/{kind}/{identifier}', form, table, parent, original

    def add_row(self, form, kind, key, **changes):
        row = dict(quantity='4', tax_price='2.5', tax_rate='0', delivery_on='2026-12-10')
        row.update(dict(product_code='ROW-P', product_name='行测试商品', unit='个') if kind == 'sales'
                   else dict(product_id=str(self.product), notes='新增行备注'))
        row.update(changes)
        form.update({f'{f}:{key}': v for f, v in row.items()})

    def test_many_rows_error_retention_correction_and_stale_replay(self):
        for kind in ('sales', 'purchase'):
            with self.subTest(kind=kind):
                url, form, table, parent, original = self.order(kind)
                keys = ['new1', 'new4', 'new7', 'new9', 'new12', 'new20']
                for key in keys:
                    self.add_row(form, kind, key)
                form['quantity:new20'] = '错误数量'
                result = self.client.post(url, data=form)
                self.assertIn(result.status_code, (400, 409))
                page = result.get_data(as_text=True)
                for key in keys:
                    self.assertIn(f'name="quantity:{key}"', page)
                self.assertIn('value="错误数量"', page)
                with connect(self.path) as db:
                    self.assertEqual(dict(db.execute(f'SELECT * FROM {table}').fetchone()), original)
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1)
                    self.assertEqual(db.execute(f'SELECT revision FROM {parent}').fetchone()[0], 0)
                # Removing a new row simply omits its fields, even with gaps in its keys.
                form = {k: v for k, v in form.items() if not k.endswith(':new9')}
                form['quantity:new20'] = '8'
                self.assertEqual(self.client.post(url, data=form).status_code, 302)
                with connect(self.path) as db:
                    rows = list(db.execute(f'SELECT * FROM {table} ORDER BY id'))
                    self.assertEqual(len(rows), 6)
                    self.assertEqual(rows[0]['id'], original['id'])
                    self.assertEqual(rows[-1]['quantity'], '8')
                    self.assertEqual(db.execute(f'SELECT revision FROM {parent}').fetchone()[0], 1)
                    self.assertEqual(db.execute('SELECT count(*) FROM erp_stock_movements_v2').fetchone()[0], 0)
                self.assertIn(self.client.post(url, data=form).status_code, (400, 409))
                with connect(self.path) as db:
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 6)

    def test_partial_late_row_not_silently_dropped(self):
        for kind in ('sales', 'purchase'):
            with self.subTest(kind=kind):
                url, form, table, parent, original = self.order(kind)
                form.update({'quantity:new41': '17', 'tax_price:new41': '2'})
                result = self.client.post(url, data=form)
                self.assertIn(result.status_code, (400, 409))
                self.assertIn('value="17"', result.get_data(as_text=True))
                self.assertIn('name="quantity:new41"', result.get_data(as_text=True))
                with connect(self.path) as db:
                    self.assertEqual(db.execute(f'SELECT revision FROM {parent}').fetchone()[0], 0)
                    self.assertEqual(db.execute(f'SELECT quantity FROM {table}').fetchone()[0], '2')

    def test_invalid_duplicate_and_excess_row_keys_do_not_write(self):
        for kind, limit in [('sales', 5000), ('purchase', 500)]:
            with self.subTest(kind=kind):
                url, form, table, parent, original = self.order(kind)
                for key in ('new0', 'new01', 'new-1', 'new9999999'):
                    self.assertEqual(self.client.post(url, data=dict(form, **{f'quantity:{key}':'3'})).status_code, 400)
                repeated = MultiDict(form)
                repeated.add('quantity:new4', '2')
                repeated.add('quantity:new4', '9')
                self.assertEqual(self.client.post(url, data=repeated).status_code, 400)
                excess = dict(form, **{f'quantity:new{i}': '' for i in range(1, limit + 2)})
                self.assertEqual(self.client.post(url, data=excess).status_code, 400)
                with connect(self.path) as db:
                    self.assertEqual(db.execute(f'SELECT revision FROM {parent}').fetchone()[0], 0)

    def test_blank_rows_are_ignored_and_approved_orders_stay_readonly(self):
        for kind in ('sales', 'purchase'):
            with self.subTest(kind=kind):
                url, form, table, parent, original = self.order(kind)
                for i in range(1, 9):
                    form.update({f'quantity:new{i}':'', f'tax_price:new{i}':'1' if kind == 'sales' else '0', f'tax_rate:new{i}':'0'})
                self.assertEqual(self.client.post(url, data=form).status_code, 302)
                with connect(self.path) as db:
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1)
                    db.execute(f"UPDATE {parent} SET status='已审核'")
                self.assertNotIn('data-add-order-row', self.client.get(url).get_data(as_text=True))
                form['revision'] = '1'
                self.add_row(form, kind, 'new15')
                self.assertIn(self.client.post(url, data=form).status_code, (400, 409))
                with connect(self.path) as db:
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1)

    def test_product_selection_fills_snapshot_and_preserves_commercial_fields(self):
        url, form, table, parent, original = self.order('sales')
        self.add_row(form, 'sales', 'new7', product_id=str(self.product), product_code='', product_name='', unit='',
                     quantity='17', tax_price='8.25', tax_rate='13', delivery_on='2027-01-15')
        self.assertEqual(self.client.post(url, data=form).status_code, 302)
        with connect(self.path) as db:
            rows = [dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY id')]
            chosen = rows[1]
            self.assertEqual([chosen[f] for f in ('product_code','product_name','unit','quantity','tax_price','tax_rate','delivery_on')],
                             ['ROW-P','行测试商品','个','17','8.25','13','2027-01-15'])
            db.execute("UPDATE erp_products_v2 SET name='新名称',active=0 WHERE id=?", (self.product,))
        # Selecting is an explicit copy; a normal edit retains the saved/imported description.
        legacy = {k: v for k, v in form.items() if ':' not in k}
        legacy['revision'] = '1'
        legacy['line_id'] = [str(r['id']) for r in rows]
        for row in rows:
            for field in ('product_code','product_name','unit','quantity','tax_price','tax_rate','delivery_on'):
                legacy[f'{field}:{row["id"]}'] = row[field]
        self.assertEqual(self.client.post(url, data=legacy).status_code, 302)
        with connect(self.path) as db:
            self.assertEqual(db.execute(f'SELECT product_name FROM {table} WHERE id=?', (chosen['id'],)).fetchone()[0], '行测试商品')
            self.assertEqual(db.execute('SELECT count(*) FROM erp_stock_movements_v2').fetchone()[0], 0)

    def test_product_selection_rejects_changed_inactive_missing_and_invalid_records(self):
        url, form, table, parent, original = self.order('sales')
        self.add_row(form, 'sales', 'new5', product_id=str(self.product))
        for changes in ({'product_id:new5':'999999'}, {'product_id:new5':'-1'}, {'product_id:new5':'9'*30},
                        {'product_code:new5':'OTHER'}, {'product_name:new5':'过期名称'}, {'unit:new5':'箱'}):
            result = self.client.post(url, data=dict(form, **changes))
            self.assertEqual(result.status_code, 409)
            self.assertIn('name="product_id:new5"', result.get_data(as_text=True))
            self.assertIn('name="quantity:new5"', result.get_data(as_text=True))
        with connect(self.path) as db:
            db.execute('UPDATE erp_products_v2 SET active=0 WHERE id=?', (self.product,))
        result = self.client.post(url, data=form)
        self.assertEqual(result.status_code, 409)
        self.assertIn('商品不存在或已停用', result.get_data(as_text=True))
        with connect(self.path) as db:
            self.assertEqual(db.execute(f'SELECT revision FROM {parent}').fetchone()[0], 0)
            self.assertEqual(dict(db.execute(f'SELECT * FROM {table}').fetchone()), original)

    def test_product_picker_catalogue_is_escaped_and_only_in_editable_details(self):
        url, form, table, parent, original = self.order('sales')
        hostile = '</script><img src=x onerror=alert(1)>'
        with connect(self.path) as db:
            db.execute('UPDATE erp_products_v2 SET name=? WHERE id=?', (hostile,self.product))
        page = self.client.get(url).get_data(as_text=True)
        self.assertIn('id="sales-product-picker"', page)
        self.assertIn('data-choose-product', page)
        self.assertNotIn(hostile, page)
        self.assertIn('\\u003c/script\\u003e', page)
        with connect(self.path) as db:
            db.execute(f"UPDATE {parent} SET status='已审核'")
        page = self.client.get(url).get_data(as_text=True)
        self.assertNotIn('id="sales-product-catalog"', page)
        self.assertNotIn('data-choose-product', page)
