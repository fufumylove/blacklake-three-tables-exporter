"""Quantity comparisons never add unlike units or manufacture absent periods."""
from datetime import datetime
import unittest
from unittest.mock import patch

from portal_tools.changxiang_ai_query import business_reports as reports
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
from tests import test_changxiang_business_reports as fixtures


class QuantityComparisonTests(unittest.TestCase):
    setUp = fixtures.BusinessReportTests.setUp
    add = fixtures.BusinessReportTests.add
    reader = fixtures.BusinessReportTests.reader
    lines = fixtures.BusinessReportTests.lines
    sales_lines = fixtures.BusinessReportTests.sales_lines

    def payload(self, **overrides):
        return {'action': 'plan_sales_comparison', 'customer': 'Sainsbury', 'metric': 'quantity',
                'start_date': '2026-01-01', 'end_date_exclusive': '2026-09-10',
                'compare_start_date': '2025-01-01', 'compare_end_date_exclusive': '2025-09-10', **overrides}

    def test_units_separate_and_missing_unit_period_stays_unknown(self):
        answer = reports.business_report(self.reader(), self.payload(), now=fixtures.NOW)
        rows = {r['unit']: r for r in answer.records}
        self.assertEqual(rows['PCS'], {'unit': 'PCS', 'current': '15', 'previous': '10', 'difference': '5', 'rate': '50.00%'})
        self.assertEqual(rows['SET']['previous'], '无记录')
        self.assertEqual(rows['SET']['difference'], '无法确定')
        self.assertEqual(answer.verification_status, 'insufficient')
        self.assertNotIn('currency', rows['PCS'])

    def test_decimal_quantities_and_negative_change_are_exact_without_price_reads(self):
        self.lines('p1')[0]['OrderQty'] = '0.1'
        self.lines('p2')[0]['OrderQty'] = '0.2'
        self.lines('2025')[0]['OrderQty'] = '0.4'
        self.sales_lines('p1')[0]['SalesPrice'] = None
        reader = self.reader()
        with patch.object(reader, 'read_active_detail_payload', wraps=reader.read_active_detail_payload) as read:
            answer = reports.business_report(reader, self.payload(keycode='K1', metrics=['quantity']), now=fixtures.NOW)
        self.assertEqual(answer.records[0]['difference'], '-0.1')
        self.assertEqual(answer.records[0]['rate'], '-25.00%')
        self.assertTrue(all(call.args[0].table_name == 'PurchasePlans' for call in read.call_args_list))

    def test_zero_quantity_period_is_not_reported_as_verified_zero_or_infinite_growth(self):
        self.lines('2025')[0]['OrderQty'] = '0'
        answer = reports.business_report(self.reader(), self.payload(keycode='K1'), now=fixtures.NOW)
        self.assertEqual(answer.records[0]['previous'], '无记录')
        self.assertEqual(answer.records[0]['difference'], '无法确定')
        self.assertIn('期间缺失', answer.records[0]['rate'])
        self.assertEqual(answer.verification_status, 'insufficient')

    def test_empty_both_periods_are_insufficient(self):
        answer = reports.business_report(self.reader(), self.payload(keycode='not-present'), now=fixtures.NOW)
        self.assertEqual(answer.records, ())
        self.assertEqual(answer.verification_status, 'insufficient')

    def test_po_count_multi_metric_and_multi_dimension_comparisons_stay_rejected(self):
        for overrides in ({'dimensions': ['customer', 'product']}, {'dimensions': ['month']},
                          {'dimensions': ['po']}, {'metric': 'batch_count'},
                          {'metrics': ['quantity', 'amount']}):
            with self.subTest(overrides=overrides), self.assertRaises(ChangxiangAIQueryError):
                reports.business_report(self.reader(), self.payload(**overrides), now=fixtures.NOW)

    def clear_plans(self):
        self.headers.clear()
        self.sales.clear()
        self.details.clear()

    def add_quantity(self, rid, year, keycode, quantity, unit='PCS', customer='C1', name='Sainsbury'):
        self.add(rid, f'{year}-05-01', [(keycode, quantity, 'not-a-price', unit)])
        self.headers[-1].update(CustomerNo=customer, CustomerShortName=name)
        self.sales[-1]['CustomerNo'] = customer
        for row in self.lines(rid):
            row['ParentRID'] = rid

    def drivers(self, **overrides):
        return reports.business_report(self.reader(), self.payload(customer='', dimensions=['product'], **overrides), now=fixtures.NOW)

    def test_product_drivers_keep_units_and_visible_schema_separate(self):
        self.clear_plans()
        for rid, year, quantity, unit in (
            ('pcs-now', 2026, '15', 'PCS'), ('pcs-before', 2025, '10', 'PCS'),
            ('set-now', 2026, '3', 'SET'), ('set-before', 2025, '1', 'SET'),
        ):
            self.add_quantity(rid, year, 'K1', quantity, unit)
        answer = self.drivers()
        rows = {row['unit']: row for row in answer.records}
        self.assertEqual(set(rows), {'PCS', 'SET'})
        self.assertEqual((rows['PCS']['difference'], rows['PCS']['rate']), ('5', '50.00%'))
        self.assertEqual((rows['SET']['difference'], rows['SET']['rate']), ('2', '200.00%'))
        self.assertTrue(all(row['contribution'] == '100.00%' for row in rows.values()))
        self.assertEqual(answer.verification_status, 'verified')
        expected = {'keycode', 'product', 'unit', 'current', 'previous', 'difference', 'rate', 'contribution', 'change_status'}
        self.assertTrue(all(set(row) == expected for row in answer.records))
        columns = {column['key']: column['label'] for column in answer.record_columns}
        self.assertEqual(columns['current'], '本期数量')
        self.assertEqual(columns['previous'], '对比期数量')
        self.assertEqual(columns['difference'], '数量差额')

    def test_decimal_entity_drivers_do_not_read_sales_price_details(self):
        self.clear_plans()
        for rid, year, quantity in (('now-a', 2026, '0.1'), ('now-b', 2026, '0.2'), ('before', 2025, '0.4')):
            self.add_quantity(rid, year, 'K1', quantity)
        reader = self.reader()
        with patch.object(reader, 'read_active_detail_payload', wraps=reader.read_active_detail_payload) as read:
            answer = reports.business_report(reader, self.payload(dimensions=['product']), now=fixtures.NOW)
        row = answer.records[0]
        self.assertEqual((row['current'], row['previous'], row['difference']), ('0.3', '0.4', '-0.1'))
        self.assertEqual((row['rate'], row['contribution']), ('-25.00%', '100.00%'))
        self.assertEqual(answer.verification_status, 'verified')
        self.assertTrue(read.call_args_list)
        self.assertTrue(all(call.args[0].table_name == 'PurchasePlans' for call in read.call_args_list))

    def test_new_and_disappearing_products_show_absence_without_losing_plan_contribution(self):
        self.clear_plans()
        for rid, year, keycode, quantity in (
            ('continuing-now', 2026, 'K1', '30'), ('continuing-before', 2025, 'K1', '10'),
            ('new', 2026, 'K2', '40'), ('lost', 2025, 'K3', '30'),
        ):
            self.add_quantity(rid, year, keycode, quantity)
        answer = self.drivers()
        rows = {row['keycode']: row for row in answer.records}
        self.assertEqual(rows['K2']['previous'], '无记录')
        self.assertEqual(rows['K2']['difference'], '40')
        self.assertEqual(rows['K2']['contribution'], '133.33%')
        self.assertIn('无法计算', rows['K2']['rate'])
        self.assertEqual(rows['K2']['change_status'], '本期新增记录')
        self.assertEqual(rows['K3']['current'], '无记录')
        self.assertEqual(rows['K3']['difference'], '-30')
        self.assertEqual(rows['K3']['rate'], '-100.00%')
        self.assertEqual(rows['K3']['contribution'], '-100.00%')
        self.assertEqual(rows['K3']['change_status'], '本期无记录')
        self.assertEqual(answer.facts, ({'label': 'PCS 全部所选范围净差额', 'value': '30'},))
        self.assertEqual(answer.verification_status, 'verified')

    def test_missing_entire_unit_period_remains_visible_outside_ranked_changes(self):
        self.clear_plans()
        self.add_quantity('pcs-now', 2026, 'K1', '10')
        self.add_quantity('pcs-before', 2025, 'K1', '20')
        self.add_quantity('set-now', 2026, 'K2', '999', 'SET')
        self.add_quantity('box-before', 2025, 'K3', '7', 'BOX')
        answer = self.drivers(direction='asc', change_filter='decrease', limit=1)
        rows = {row['unit']: row for row in answer.records}
        self.assertEqual(set(rows), {'PCS', 'SET', 'BOX'})
        self.assertEqual(rows['PCS']['difference'], '-10')
        self.assertEqual(rows['SET']['previous'], '无记录')
        self.assertEqual(rows['SET']['difference'], '无法确定')
        self.assertIn('期间缺失', rows['SET']['contribution'])
        self.assertEqual(rows['BOX']['current'], '无记录')
        self.assertEqual(rows['BOX']['difference'], '无法确定')
        self.assertIn('期间缺失', rows['BOX']['contribution'])
        self.assertNotIn('999', {fact['value'] for fact in answer.facts})
        self.assertEqual(answer.verification_status, 'insufficient')

    def test_growth_and_decline_top_one_keep_ties_and_full_scope_denominator(self):
        self.clear_plans()
        for keycode, current, previous in (
            ('K1', '30', '10'), ('K2', '40', '20'), ('K3', '25', '20'),
            ('K4', '10', '30'), ('K5', '10', '30'), ('K6', '10', '15'), ('K7', '20', '10'),
        ):
            self.add_quantity(keycode+'-now', 2026, keycode, current)
            self.add_quantity(keycode+'-before', 2025, keycode, previous)
        for direction, change_filter, winners, contribution in (
            ('desc', 'increase', {'K1', 'K2'}, '200.00%'),
            ('asc', 'decrease', {'K4', 'K5'}, '-200.00%'),
        ):
            with self.subTest(change_filter=change_filter):
                answer = self.drivers(direction=direction, change_filter=change_filter, limit=1)
                self.assertEqual({row['keycode'] for row in answer.records}, winners)
                self.assertEqual({row['contribution'] for row in answer.records}, {contribution})
                self.assertEqual(answer.facts, ({'label': 'PCS 全部所选范围净差额', 'value': '10'},))

    def test_zero_net_quantity_has_differences_but_no_contribution_percentage(self):
        self.clear_plans()
        for rid, year, keycode, quantity in (
            ('a-now', 2026, 'K1', '20'), ('a-before', 2025, 'K1', '10'),
            ('b-now', 2026, 'K2', '10'), ('b-before', 2025, 'K2', '20'),
        ):
            self.add_quantity(rid, year, keycode, quantity)
        answer = self.drivers()
        self.assertEqual({row['difference'] for row in answer.records}, {'10', '-10'})
        self.assertTrue(all('净差额为零' in row['contribution'] for row in answer.records))
        self.assertEqual(answer.facts[0]['value'], '0')
        self.assertEqual(answer.verification_status, 'verified')

    def test_zero_only_unit_period_is_not_made_complete_by_a_different_unit(self):
        self.clear_plans()
        for rid, year, keycode, quantity, unit in (
            ('pcs-now', 2026, 'K1', '20', 'PCS'), ('pcs-before', 2025, 'K1', '10', 'PCS'),
            ('set-now', 2026, 'K2', '2', 'SET'), ('set-zero', 2025, 'K2', '0', 'SET'),
        ):
            self.add_quantity(rid, year, keycode, quantity, unit)
        answer = self.drivers()
        row = next(row for row in answer.records if row['unit'] == 'SET')
        self.assertEqual(row['previous'], '无记录')
        self.assertEqual(row['difference'], '无法确定')
        self.assertEqual(answer.verification_status, 'insufficient')

    def test_units_rank_independently_and_no_decline_does_not_select_smallest_increase(self):
        self.clear_plans()
        for keycode, unit, current, previous in (
            ('P1', 'PCS', '15', '10'), ('P2', 'PCS', '30', '10'),
            ('S1', 'SET', '3', '1'), ('S2', 'SET', '9', '1'),
        ):
            self.add_quantity(keycode+'-now', 2026, keycode, current, unit)
            self.add_quantity(keycode+'-before', 2025, keycode, previous, unit)
        answer = self.drivers(direction='desc', change_filter='increase', limit=1)
        self.assertEqual({(row['keycode'], row['unit']) for row in answer.records}, {('P2', 'PCS'), ('S2', 'SET')})
        self.assertEqual({row['contribution'] for row in answer.records}, {'80.00%'})
        declined = self.drivers(direction='asc', change_filter='decrease', limit=1)
        self.assertEqual(declined.records, ())
        self.assertIn('没有符合该增减方向', declined.answer)

    def test_quantity_comparison_by_customer_uses_customer_numbers_not_display_names(self):
        self.clear_plans()
        for rid, year, customer, quantity in (
            ('a-now', 2026, 'C1', '15'), ('a-before', 2025, 'C1', '10'),
            ('b-now', 2026, 'C2', '8'), ('b-before', 2025, 'C2', '10'),
        ):
            self.add_quantity(rid, year, 'K1', quantity, customer=customer, name='Same Display Name')
        answer = reports.business_report(self.reader(), self.payload(customer='', dimensions=['customer']), now=fixtures.NOW)
        self.assertEqual({row['customer_id']: row['difference'] for row in answer.records}, {'c1': '5', 'c2': '-2'})
        self.assertTrue(all(row['customer'] == 'Same Display Name' for row in answer.records))
        self.headers[0]['CustomerNo'] = ''
        with self.assertRaises(ChangxiangAIQueryError):
            reports.business_report(self.reader(), self.payload(customer='', dimensions=['customer']), now=fixtures.NOW)

    def test_unlabelled_units_never_form_a_verified_comparison_partition(self):
        self.clear_plans()
        self.add_quantity('unlabelled-now', 2026, 'K1', '15', '')
        self.add_quantity('unlabelled-before', 2025, 'K1', '10', '')
        for dimensions in ([], ['product'], ['customer']):
            with self.subTest(dimensions=dimensions):
                answer = reports.business_report(self.reader(), self.payload(dimensions=dimensions), now=fixtures.NOW)
                self.assertEqual(answer.verification_status, 'insufficient')
                self.assertEqual(answer.records[0]['unit'], '未标单位')
                self.assertEqual(answer.records[0]['difference'], '无法确定')
                self.assertIn('无法计算', answer.records[0]['rate'])
                if dimensions:
                    self.assertIn('无法计算', answer.records[0]['contribution'])
                    self.assertEqual(answer.facts, ())

    def test_customer_drivers_keep_new_and_disappearing_customer_identities(self):
        self.clear_plans()
        for rid, year, customer, quantity in (
            ('a-now', 2026, 'C1', '30'), ('a-before', 2025, 'C1', '10'),
            ('new', 2026, 'C2', '40'), ('lost', 2025, 'C3', '30'),
        ):
            self.add_quantity(rid, year, 'K1', quantity, customer=customer, name='Same Display Name')
        answer = reports.business_report(self.reader(), self.payload(customer='', dimensions=['customer']), now=fixtures.NOW)
        rows = {row['customer_id']: row for row in answer.records}
        self.assertEqual(set(rows), {'c1','c2','c3'})
        self.assertEqual((rows['c2']['previous'], rows['c2']['difference'], rows['c2']['contribution']), ('无记录','40','133.33%'))
        self.assertEqual((rows['c3']['current'], rows['c3']['difference'], rows['c3']['contribution']), ('无记录','-30','-100.00%'))
        self.assertEqual(answer.verification_status, 'verified')

    def test_entity_yoy_and_month_over_month_dates_are_server_pinned(self):
        cases = (
            ('最近一个月销量同比按客户列出差额贡献', ('2026-08-11','2026-09-10','2025-08-11','2025-09-10')),
            ('上个月销量环比按客户列出差额贡献', ('2026-08-01','2026-09-01','2026-07-01','2026-08-01')),
            ('2026年8月销量环比按客户列出差额贡献', ('2026-08-01','2026-09-01','2026-07-01','2026-08-01')),
            ('最近一个月销量环比按客户列出差额贡献', ('2026-08-11','2026-09-10','2026-07-12','2026-08-11')),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                fixed = reports.pin_report_dates(self.payload(dimensions=['customer']), question, now=fixtures.NOW)
                actual = tuple(fixed[name] for name in ('start_date','end_date_exclusive','compare_start_date','compare_end_date_exclusive'))
                self.assertEqual(actual, expected)

    def test_unclear_comparison_periods_cannot_use_model_invented_payload_dates(self):
        for question in ('销量环比按客户列出差额贡献', '今年销量增长最多的客户是谁', '销量同比按产品列出差额贡献'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError) as error:
                reports.pin_report_dates(self.payload(dimensions=['customer']), question, now=fixtures.NOW)
            self.assertEqual(error.exception.code, 'query_clarification_needed')

    def test_same_period_quantity_does_not_rewrite_amount_comparison(self):
        answer = reports.business_report(self.reader(), self.payload(metric='amount', start_date='2025-01-01',
            end_date_exclusive='2026-01-01', compare_start_date='2024-01-01', compare_end_date_exclusive='2025-01-01'), now=fixtures.NOW)
        self.assertEqual(answer.records[0]['difference'], '20')
        self.assertEqual(answer.records[0]['rate'], '25.00%')

    def test_this_year_against_last_year_same_period_uses_today_and_calendar_boundaries(self):
        fixed = reports.pin_report_dates(self.payload(), '今年出了多少货，与去年同期比较销量', now=fixtures.NOW)
        self.assertEqual((fixed['start_date'], fixed['end_date_exclusive']), ('2026-01-01', '2026-09-10'))
        self.assertEqual((fixed['compare_start_date'], fixed['compare_end_date_exclusive']), ('2025-01-01', '2025-09-10'))
        fixed = reports.pin_report_dates(self.payload(), '今年销量同比', now=datetime(2024, 2, 29, 12))
        self.assertEqual(fixed['end_date_exclusive'], '2024-03-01')
        self.assertEqual(fixed['compare_end_date_exclusive'], '2023-03-01')

    def test_rolling_month_same_period_preserves_both_calendar_endpoints(self):
        fixed = reports.pin_report_dates(self.payload(), '最近一个月销量与去年同期比较', now=fixtures.NOW)
        self.assertEqual((fixed['start_date'], fixed['end_date_exclusive']), ('2026-08-11', '2026-09-10'))
        self.assertEqual((fixed['compare_start_date'], fixed['compare_end_date_exclusive']), ('2025-08-11', '2025-09-10'))

    def test_same_period_needs_an_unambiguous_current_window(self):
        with self.assertRaises(ChangxiangAIQueryError):
            reports.pin_report_dates(self.payload(), '出货数量与去年同期比较', now=fixtures.NOW)
