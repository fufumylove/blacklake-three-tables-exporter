"""Purchase currency selection, historical snapshots and import transaction boundaries."""
import csv
import io
import tempfile
import unittest
from pathlib import Path
from flask import Flask

from portal_tools.materials_erp.inventory_store import add_master, initialize
from portal_tools.materials_erp.purchase_store import create_purchase_order, update_purchase_order
from portal_tools.materials_erp.purchase_contract import decode, purchase_document
from portal_tools.materials_erp.purchase_import import TEMPLATE_HEADERS, parse_purchase_file, prepare_purchase, preview_purchase, commit_purchase
from portal_tools.materials_erp.sales_store import connect
from portal_tools.materials_erp.operations_web import register_operations_v2


class CurrencyPurchaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'erp.db'
        self.product = add_master(self.path, 'product', code='M1', name='原料', unit='米', actor_id=1)
        self.usd = add_master(self.path, 'currency', code='USD', name='美元', actor_id=1, fields={'symbol':'$'})
        self.cny = add_master(self.path, 'currency', code='CNY', name='人民币', actor_id=1, fields={'symbol':'¥'})
        self.other_kind = add_master(self.path, 'department', code='D1', name='部门', actor_id=1)
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        self.denied = False
        app.add_url_rule('/sales', endpoint='materials_erp_sales_v2', view_func=lambda:'')
        register_operations_v2(app, db_path=lambda:self.path, require_access=lambda *_:None,
            current_user_id=lambda:1, csrf_token=lambda:'csrf', can_write=lambda:True,
            can_action=lambda m,a:not (self.denied and a=='create'))
        self.client = app.test_client()

    def create(self, **overrides):
        values = dict(order_no='P1', supplier='供方', currency='手填旧币别', currency_id=self.usd,
            actor_id=1, lines=[dict(product_id=self.product, quantity='3', tax_price='1.25', tax_rate='0')])
        values.update(overrides)
        return create_purchase_order(self.path, **values)

    def read(self, identifier):
        with connect(self.path) as db:
            return dict(db.execute('SELECT * FROM erp_purchase_orders_v2 WHERE id=?', (identifier,)).fetchone())

    def edit(self, identifier, **overrides):
        order = self.read(identifier)
        with connect(self.path) as db:
            lines = [dict(r) for r in db.execute('SELECT * FROM erp_purchase_lines_v2 WHERE order_id=?', (identifier,))]
        values = dict(supplier=order['supplier'], currency=order['currency'], lines=lines,
            expected_ids=[str(r['id']) for r in lines], expected_revision=order['revision'], actor_id=1)
        values.update(overrides)
        update_purchase_order(self.path, identifier, **values)

    def parsed(self, rows):
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(TEMPLATE_HEADERS)
        writer.writerows(rows)
        return parse_purchase_file(output.getvalue().encode(), 'orders.csv')

    def test_snapshot_survives_master_edits_disable_and_print_then_explicit_unlink(self):
        identifier = self.create()
        order = self.read(identifier)
        self.assertEqual((order['currency_id'], order['currency']), (self.usd, 'USD'))
        snapshot = decode(order['currency_json'])
        self.assertEqual((snapshot['name'], snapshot['symbol']), ('美元', '$'))
        with connect(self.path) as db:
            db.execute("UPDATE erp_basic_records_v2 SET name='美元新名',symbol='US$',active=0 WHERE id=?", (self.usd,))
        self.edit(identifier, currency_id=self.usd)
        saved = self.read(identifier)
        self.assertEqual(saved['currency_json'], order['currency_json'])
        self.assertEqual(saved['currency'], 'USD')
        page = self.client.get(f'/materials-erp/v2/purchase/{identifier}').get_data(as_text=True)
        self.assertIn('当前关联资料不可选 · 美元', page)
        with connect(self.path) as db:
            printed = purchase_document(db, identifier)
        self.assertEqual(printed['currency_snapshot'], snapshot)
        self.assertEqual(printed['total_text'], '3.75 USD')
        with self.assertRaisesRegex(ValueError, '手工填写'):
            self.edit(identifier, currency='EUR')
        self.edit(identifier, currency_id=self.cny, currency='USD')
        self.assertEqual(self.read(identifier)['currency'], 'CNY')
        self.edit(identifier, currency_id='', currency='本单约定币别')
        saved = self.read(identifier)
        self.assertIsNone(saved['currency_id'])
        self.assertEqual(saved['currency'], '本单约定币别')
        self.assertEqual(decode(saved['currency_json']), {})

    def test_invalid_currency_stale_revision_and_disabled_new_selection_roll_back(self):
        identifier = self.create()
        original = self.read(identifier)
        for invalid in (self.other_kind, 99999, '-1', '1.0', 'abc', '１'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.edit(identifier, currency_id=invalid)
            self.assertEqual(self.read(identifier), original)
            with self.assertRaises(ValueError):
                self.create(order_no='BAD', currency_id=invalid)
        with connect(self.path) as db:
            db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?', (self.cny,))
        with self.assertRaisesRegex(ValueError, '停用'):
            self.edit(identifier, currency_id=self.cny)
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.edit(identifier, currency_id=self.usd, expected_revision=999)
        self.assertEqual(self.read(identifier), original)
        with connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT quantity,tax_price FROM erp_purchase_lines_v2').fetchone()[:], ('3','1.25'))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_legacy_manual_currency_is_never_matched_implicitly(self):
        identifier = self.create(currency_id=None, currency='美元')
        initialize(self.path)
        self.edit(identifier)
        saved = self.read(identifier)
        self.assertEqual(saved['currency'], '美元')
        self.assertIsNone(saved['currency_id'])
        self.assertEqual(decode(saved['currency_json']), {})

    def test_web_error_retains_selection_no_js_uses_canonical_code_and_permissions(self):
        data = dict(csrf_token='csrf', order_no='WEB', supplier='供方', currency='人民币',
            currency_id=str(self.usd), product_id=str(self.product), quantity='0', tax_price='2', tax_rate='0')
        response = self.client.post('/materials-erp/v2/purchase', data=data)
        self.assertEqual(response.status_code, 400)
        page = response.get_data(as_text=True)
        self.assertIn('data-currency-code="USD" selected', page)
        self.assertIn('name="currency" value="USD"', page)
        data['quantity'] = '4'
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data=data).status_code, 302)
        with connect(self.path) as db:
            saved = dict(db.execute("SELECT * FROM erp_purchase_orders_v2 WHERE order_no='WEB'").fetchone())
        self.assertEqual((saved['currency_id'], saved['currency']), (self.usd,'USD'))
        self.denied = True
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data=data).status_code,403)
        self.denied = False
        data['csrf_token'] = 'bad'
        self.assertEqual(self.client.post('/materials-erp/v2/purchase', data=data).status_code,403)

    def test_import_currency_preview_freezes_name_symbol_and_manual_text(self):
        parsed = self.parsed([
            ['I1','供方','美元','M1','3','1.25','0','','USD'],
            ['I2','供方','美元','M1','4','2','0','',''],
            ['BAD','供方','人民币','M1','4','2','0','','USD'],
        ])
        with connect(self.path) as db:
            prepared = prepare_purchase(db, parsed)
            db.execute("UPDATE erp_basic_records_v2 SET name='美元新名',symbol='US$' WHERE id=?", (self.usd,))
        with connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            preview = preview_purchase(db, prepared)
            self.assertEqual(preview['eligible_count'], 2)
            self.assertEqual(preview['items'][0]['currency_snapshot']['name'], '美元')
            result = commit_purchase(db, prepared, 1)
            self.assertEqual(result['imported'], ['I1','I2'])
            saved = [dict(r) for r in db.execute('SELECT * FROM erp_purchase_orders_v2 ORDER BY id')]
        self.assertEqual((saved[0]['currency_id'], saved[0]['currency']), (self.usd,'USD'))
        self.assertEqual(decode(saved[0]['currency_json'])['symbol'], '$')
        self.assertEqual((saved[1]['currency_id'], saved[1]['currency']), (None,'美元'))
        self.assertTrue(any('货币编码与币别不一致' in r['reason'] for r in result['failures']))

    def test_import_state_identity_change_and_mixed_association_block_entire_orders(self):
        for change in ('disable', 'rename_code', 'replace'):
            with self.subTest(change=change), connect(self.path) as db:
                parsed = self.parsed([['I-'+change,'供方','美元','M1','3','1','0','','USD']])
                prepared = prepare_purchase(db, parsed)
                db.execute('SAVEPOINT currency_change')
                if change == 'disable':
                    db.execute('UPDATE erp_basic_records_v2 SET active=0 WHERE id=?',(self.usd,))
                elif change == 'rename_code':
                    db.execute("UPDATE erp_basic_records_v2 SET code='USX' WHERE id=?",(self.usd,))
                else:
                    db.execute('DELETE FROM erp_basic_records_v2 WHERE id=?',(self.usd,))
                    db.execute("INSERT INTO erp_basic_records_v2(id,kind,code,name) VALUES(99,'currency','USD','美元')")
                self.assertEqual(commit_purchase(db,prepared,1)['imported'], [])
                db.execute('ROLLBACK TO currency_change')
                db.execute('RELEASE currency_change')
        parsed = self.parsed([
            ['MIX','供方','USD','M1','3','1','0','','USD'],
            ['MIX','供方','USD','M1','3','1','0','',''],
            ['BADCODE','供方','欧元','M1','3','1','0','','EUR'],
        ])
        with connect(self.path) as db:
            self.assertEqual(commit_purchase(db,prepare_purchase(db,parsed),1)['imported'], [])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM erp_purchase_orders_v2').fetchone()[0],0)
