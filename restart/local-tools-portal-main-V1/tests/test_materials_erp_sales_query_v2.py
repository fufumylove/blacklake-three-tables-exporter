"""Sales-list completeness, filter and monetary summary regressions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from flask import Flask

from portal_tools.materials_erp.sales_store import connect, initialize
from portal_tools.materials_erp.sales_query import filters_from, list_sales
from portal_tools.materials_erp.sales_web import register_sales_v2
from portal_tools.materials_erp.operations_web import register_operations_v2


class SalesListTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'erp.db'
        initialize(self.path)
        with connect(self.path) as db:
            for index, currency in enumerate(('USD', '人民币'), start=1):
                db.execute('INSERT INTO sales_orders_v2(id,order_no,order_on,customer_code,customer_name,po_number,currency,status) VALUES(?,?,?,?,?,?,?,?)',
                           (index, f'SO-{index}', '2026-10-01' if index == 1 else '2026-10-28', 'C1', '客户甲', 'PO-TEST', currency, '未审核' if index == 1 else '已审核'))
            db.executemany('INSERT INTO sales_order_lines_v2(order_id,line_no,product_code,product_name,unit,quantity,tax_price,delivery_on) VALUES(?,?,?,?,?,?,?,?)',
                           [(1, i, f'P-{i:04}', '午餐包', '个', '0.1', '1.125', '2026-11-01') for i in range(1, 2002)])
            db.execute('INSERT INTO sales_order_lines_v2(order_id,line_no,product_code,product_name,unit,quantity,tax_price,delivery_on) VALUES(?,?,?,?,?,?,?,?)',
                       (2, 1, 'P_100%', '水杯', '箱', '3', '1.125', '2026-12-01'))

    def listing(self, **values):
        with connect(self.path) as db:
            return list_sales(db, filters_from(values))

    def test_no_2000_row_truncation_and_stable_pagination(self):
        first = self.listing()
        last = self.listing(page='999999')
        self.assertEqual((first['line_count'], first['order_count'], first['pages']), (2002, 2, 1))
        self.assertEqual(len(first['rows']), 2002)
        self.assertEqual((last['page'], len(last['rows'])), (1, 2002))
        self.assertEqual(last['rows'][-1]['product_code'], 'P-2001')
        self.assertEqual(str(first['quantity_totals']['个']), '200.1')
        self.assertEqual(str(first['amount_totals']['USD']), '220.11')
        self.assertEqual(str(first['amount_totals']['人民币']), '3.38')
        self.assertEqual([len(g) for g in first['groups']], [1, 2001])

    def test_combined_filters_and_literal_search(self):
        for keyword in ('P_100%', '_', '%', '水杯'):
            result = self.listing(q=keyword)
            self.assertEqual(result['line_count'], 1)
            self.assertEqual(result['rows'][0]['order_no'], 'SO-2')
        self.assertEqual(self.listing(q="' OR 1=1 --")['line_count'], 0)
        self.assertEqual(self.listing(q='PO-TEST', status='已审核', date_from='2026-10-28', date_to='2026-10-28', due_from='2026-12-01', due_to='2026-12-01')['line_count'], 1)
        self.assertEqual(self.listing(status='未审核', due_from='2026-12-01')['line_count'], 0)
        self.assertEqual(self.listing(q='C1')['order_count'], 2)

    def test_invalid_filters_rejected(self):
        for values in ({'date_from': '2026-02-30'}, {'date_from':'20261001'},
                       {'date_from': '2026-11-01', 'date_to': '2026-10-01'},
                       {'due_from':'2026-12-01', 'due_to':'2026-01-01'},
                       {'status': 'bogus'}, {'page': '0'}, {'page': 'oops'},
                       {'page_size':'500000'}, {'q': 'x' * 161}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                filters_from(values)

    def test_web_links_preserve_filters_and_approval_return(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        app.secret_key = 'test'
        app.add_url_rule('/legacy', endpoint='materials_erp_home', view_func=lambda: 'legacy')
        options = dict(db_path=lambda: self.path, require_access=lambda *_: None, current_user_id=lambda:1,
                       csrf_token=lambda:'csrf-test', can_write=lambda:True)
        register_sales_v2(app, **options)
        register_operations_v2(app, **options)
        client = app.test_client()
        response = client.get('/materials-erp/v2/sales?q=SO-1&page=2&page_size=100&cf_product_name_op=contains&cf_product_name_value=午餐包')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('共 2001 条明细（1 张订单）', html)
        self.assertIn('第 1 / 1 页', html)
        self.assertIn('rowspan="2001"', html)
        self.assertEqual(html.count('data-filter-key='), 16)
        self.assertIn('name="cf_product_name_op" value="contains"', html)
        self.assertIn('cf_product_name_op=contains', html)
        self.assertIn('name="q" value="SO-1"', html)
        self.assertNotIn('SO-2</a>', html)
        self.assertEqual(client.get('/materials-erp/v2/sales?date_from=wrong').status_code, 400)
        response = client.post('/materials-erp/v2/sales/1/approval', data={'csrf_token':'csrf-test', 'action':'审核', 'q':'SO-1', 'page':'2', 'page_size':'100'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('q=SO-1', response.location)
        self.assertIn('page=2', response.location)
        self.assertEqual(client.get(response.location).status_code, 200)

    def test_order_pages_and_whole_order_search(self):
        with connect(self.path) as db:
            for index in range(3, 54):
                db.execute("INSERT INTO sales_orders_v2(id,order_no,order_on,currency,customer_code,customer_name,po_number) VALUES(?,?,?,?,'C1','客户甲','PO')", (index, f'SO-{index}', '2026-10-29', 'USD'))
                db.execute("INSERT INTO sales_order_lines_v2(order_id,line_no,product_code,product_name,unit,quantity,tax_price,delivery_on) VALUES(?,1,'NEW','新增商品','个','1.234567','2','2026-11-01')", (index,))
        first, last = self.listing(), self.listing(page=2)
        self.assertEqual((first['order_count'], first['pages'], len(first['groups'])), (53, 2, 50))
        self.assertEqual([len(g) for g in last['groups']], [1, 1, 2001])
        self.assertEqual(last['offset'], 50)
        self.assertFalse({r['order_id'] for r in first['rows']} & {r['order_id'] for r in last['rows']})
        self.assertEqual(first['rows'][0]['display_numbers']['quantity'], '1.234567')
        match = self.listing(q='P-2001', due_from='2026-11-01', due_to='2026-11-01')
        self.assertEqual((match['line_count'], match['order_count']), (2001, 1))
        self.assertEqual(match['amount_totals']['USD'], '220.11')

    def test_column_operators_and_literal_values(self):
        for op, value, orders in [('contains', '100%', 1), ('not_contains', '100%', 1),
                                  ('eq', 'p_100%', 1), ('ne', 'P_100%', 1),
                                  ('starts', 'P_', 1), ('ends', '%', 1),
                                  ('empty', '', 0), ('not_empty', '', 2)]:
            with self.subTest(op=op):
                result = self.listing(cf_product_code_op=op, cf_product_code_value=value)
                self.assertEqual(result['order_count'], orders)
        self.assertEqual(self.listing(cf_product_code_op='contains', cf_product_code_value="' OR 1=1 --")['order_count'], 0)
        self.assertEqual(self.listing(cf_purchaser_op='empty')['order_count'], 2)
        self.assertEqual(self.listing(cf_purchaser_op='not_empty')['order_count'], 0)

    def test_column_decimal_combination_and_whole_order_totals(self):
        result = self.listing(cf_quantity_op='eq', cf_quantity_value='3.000',
                              cf_gross_amount_op='eq', cf_gross_amount_value='3.38')
        self.assertEqual(result['order_count'], 1)
        self.assertEqual(result['amount_totals'], {'人民币': '3.38'})
        result = self.listing(cf_product_code_op='eq', cf_product_code_value='P-2001',
                              cf_currency_op='eq', cf_currency_value='USD')
        self.assertEqual(result['line_count'], 2001)
        self.assertEqual(result['amount_totals'], {'USD': '220.11'})
        # Conditions on two detail columns must match the same detail.
        self.assertEqual(self.listing(cf_product_code_op='eq', cf_product_code_value='P-2001',
                                     cf_quantity_op='eq', cf_quantity_value='3')['order_count'], 0)
        self.assertEqual(self.listing(cf_gross_amount_op='eq', cf_gross_amount_value='0.11')['order_count'], 1)

    def test_column_filter_validation(self):
        for values in [{'cf_fake_op':'eq'}, {'cf_quantity_op':'eq', 'cf_quantity_value':'NaN'},
                       {'cf_quantity_op':'eq','cf_quantity_value':'Infinity'},
                       {'cf_order_no_op':'SQL'}, {'cf_order_no_op':'eq'},
                       {'cf_order_no_value':'SO'}, {'cf_order_no_op':'contains','cf_order_no_value':'x'*161}]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                filters_from(values)
        self.assertEqual(filters_from({'cf_quantity_op':'eq','cf_quantity_value':'1,000.00'})['cf_quantity_value'], '1000.00')
