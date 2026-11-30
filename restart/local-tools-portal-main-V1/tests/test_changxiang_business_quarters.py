from __future__ import annotations

import json
import unittest
from datetime import date, datetime
from types import SimpleNamespace

from portal_tools.changxiang_ai_query.business_policy import requested_report_dimensions, validate_business_action
from portal_tools.changxiang_ai_query.business_reports import business_report, pin_report_dates, resolved_report_windows
from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
from tests import test_changxiang_business_reports as fixtures


NOW = datetime(2026, 9, 29, 12)


class BusinessQuarterTests(unittest.TestCase):
    def setUp(self):
        self.source = fixtures.BusinessReportTests()
        self.source.setUp()
        self.source.headers.clear()
        self.source.sales.clear()
        self.source.details.clear()

    def add(self, rid, day, lines=None, *, currency='USD', customer='C1', po=None):
        self.source.add(rid, day, lines or [('K1', '1', '1', 'PCS')], currency=currency)
        self.source.headers[-1].update(CustomerNo=customer, CustomerShortName=customer)
        self.source.sales[-1]['CustomerNo'] = customer
        for line in self.source.lines(rid):
            line['pid'] = rid
        for line in self.source.sales_lines(rid):
            line['pid'] = 'SO' + rid
        if po:
            self.source.headers[-1]['CustomerContractNo'] = po

    def query(self, **overrides):
        payload = dict(action='plan_sales_detail', customer='', start_date='2026-01-01',
                       end_date_exclusive='2027-01-01', metrics=['quantity', 'amount', 'batch_count'],
                       dimensions=['quarter'])
        payload.update(overrides)
        return business_report(self.source.reader(), payload, now=NOW)

    def test_calendar_boundaries_numeric_order_and_exclusive_year_end(self):
        for index, day in enumerate(('2026-12-31', '2026-01-01', '2026-04-01', '2026-03-31',
                                     '2026-07-01', '2026-06-30', '2026-10-01', '2026-09-30', '2027-01-01')):
            self.add(str(index), day)
        answer = self.query()
        quarter_order = list(dict.fromkeys(row['quarter'] for row in answer.records))
        self.assertEqual(quarter_order, ['2026-Q1', '2026-Q2', '2026-Q3', '2026-Q4'])
        self.assertEqual({r['value'] for r in answer.records}, {'2'})
        self.assertEqual(answer.verification_status, 'verified')
        self.assertTrue(any('自然季度为' in text for text in answer.warnings))

    def test_same_quarter_number_across_years_and_leap_day_are_separate(self):
        self.add('first', '2024-02-29')
        self.add('second', '2025-01-01')
        self.add('last', '2025-12-31')
        self.add('current', '2026-01-01')
        answer = business_report(self.source.reader(), dict(action='plan_sales_detail', customer='',
            scope='history', metrics=['quantity'], dimensions=['quarter']), now=NOW)
        self.assertEqual([r['quarter'] for r in answer.records], ['2024-Q1', '2025-Q1', '2025-Q4', '2026-Q1'])
        self.assertEqual({r['value'] for r in answer.records}, {'1'})

    def test_multiple_metrics_keep_units_currencies_customers_and_global_po_sets(self):
        self.add('a', '2026-01-01', [('K1', '2', '0.1', 'PCS'), ('K2', '3', '0.2', 'SET')], po='POsame')
        self.add('b', '2026-03-31', [('K1', '7', '0.3', 'PCS')], currency='CNY', po='POsame')
        self.add('c', '2026-04-01', [('K1', '5', '0.4', 'PCS')], po='POsame')
        self.add('d', '2026-01-01', [('K1', '11', '2', 'PCS')], customer='C2', po='POsame')
        answer = self.query(dimensions=['quarter', 'customer'])
        rows = {(r['quarter'], r['customer_id'], r['metric'], r['unit']): r['value'] for r in answer.records}
        self.assertEqual(rows['2026-Q1', 'c1', '销量（计划数量）', 'PCS'], '9')
        self.assertEqual(rows['2026-Q1', 'c1', '销量（计划数量）', 'SET'], '3')
        self.assertEqual(rows['2026-Q1', 'c1', '销售金额', 'USD'], '0.8')
        self.assertEqual(rows['2026-Q1', 'c1', '销售金额', 'CNY'], '2.1')
        self.assertEqual(rows['2026-Q1', 'c1', '客户 PO 次数', '次'], '1')
        self.assertEqual(rows['2026-Q2', 'c1', '客户 PO 次数', '次'], '1')
        self.assertEqual(rows['2026-Q1', 'c2', '客户 PO 次数', '次'], '1')
        self.assertEqual(answer.facts[2]['value'], '2 次')

    def test_year_to_date_excludes_future_and_does_not_fill_empty_quarters(self):
        self.add('q1', '2026-01-01')
        self.add('today', '2026-09-29')
        self.add('tomorrow', '2026-09-30')
        self.add('future', '2026-10-01')
        payload = pin_report_dates(dict(action='plan_sales_detail', customer='',
            metrics=['quantity', 'amount'], dimensions=['quarter']), '今年按季度统计销量和销售额', now=NOW)
        answer = business_report(self.source.reader(), payload, now=NOW)
        self.assertEqual(payload['end_date_exclusive'], '2026-09-30')
        self.assertEqual({r['quarter'] for r in answer.records}, {'2026-Q1', '2026-Q3'})
        self.assertEqual({r['value'] for r in answer.records}, {'1'})

    def test_legacy_quarter_contract_and_three_dimensions(self):
        self.add('q1', '2026-01-01')
        payload = dict(action='plan_sales_detail', customer='', metric='amount', group_by='quarter',
                       start_date='2026-01-01', end_date_exclusive='2027-01-01')
        answer = business_report(self.source.reader(), payload, now=NOW)
        self.assertEqual(answer.records[0]['quarter'], '2026-Q1')
        self.assertEqual(answer.records[0]['metric'], '销售金额')
        answer = self.query(dimensions=['quarter', 'customer', 'product'])
        self.assertEqual(answer.records[0]['customer_id'], 'c1')
        self.assertEqual(answer.records[0]['keycode'], 'K1')

    def test_quarter_shape_preserves_missing_price_and_po_failures(self):
        self.add('q1', '2026-01-01', po='A,B')
        self.assertEqual(self.query().verification_status, 'insufficient')
        self.source.headers[-1]['CustomerContractNo'] = 'PO1'
        self.source.sales_lines('q1')[0]['SalesPrice'] = ''
        answer = self.query()
        self.assertEqual(answer.verification_status, 'insufficient')
        self.assertFalse(answer.records)

    def test_quarter_comparison_executes_exact_windows_not_whole_years(self):
        self.add('current', '2025-04-01', [('K1', '3', '2', 'PCS')])
        self.add('previous', '2024-06-30', [('K1', '2', '1', 'PCS')])
        self.add('outside', '2025-07-01', [('K1', '1000', '10', 'PCS')])
        for question in ('2025年第二季度和2024年第二季度销售额差多少',
                         '去年第二季度比前年第二季度销售额差多少'):
            payload = pin_report_dates(dict(action='plan_sales_comparison', customer='',
                start_date='2025-01-01', end_date_exclusive='2026-01-01',
                compare_start_date='2024-01-01', compare_end_date_exclusive='2025-01-01'), question, now=NOW)
            validate_business_action(question, payload)
            answer = business_report(self.source.reader(), payload, now=NOW)
            self.assertEqual(answer.records[0]['difference'], '4')
            self.assertEqual(answer.records[0]['rate'], '200.00%')
            self.assertEqual(answer.verification_status, 'verified')

    def test_quarter_dimension_ranking_retains_correct_calendar_identity(self):
        self.add('first', '2026-01-01')
        self.add('second', '2026-04-01', [('K1', '2', '1', 'PCS')])
        payload = dict(action='plan_business_ranking', customer='', dimensions=['quarter'],
                       metrics=['quantity'], rank_metric='quantity', limit=1)
        validate_business_action('今年哪个季度销量最高', payload)
        answer = business_report(self.source.reader(), pin_report_dates(payload, '今年哪个季度销量最高', now=NOW), now=NOW)
        self.assertEqual(answer.records[0]['quarter'], '2026-Q2')
        self.assertEqual(answer.records[0]['value'], '2')

    def test_real_agent_entry_preserves_quarter_and_two_metrics(self):
        self.add('q2', '2026-04-01')
        calls = []
        def create(**kwargs):
            calls.append(kwargs)
            payload = dict(action='plan_sales_detail', customer='', metrics=['quantity', 'amount'], dimensions=['quarter'])
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        agent = DeepSeekGeneralQueryAgent('/unused', api_key='fake', base_url='', model='fake',
            reader_factory=lambda _: self.source.reader(), client_factory=lambda **_: client)
        answer = agent.answer('今年按季度统计销量和销售额', now=NOW)
        self.assertEqual(len(calls), 1)
        self.assertEqual({r['quarter'] for r in answer.records}, {'2026-Q2'})
        self.assertEqual({r['metric'] for r in answer.records}, {'销量（计划数量）', '销售金额'})


class BusinessQuarterPolicyTests(unittest.TestCase):
    def test_quarter_grouping_aliases_and_omissions(self):
        payload = dict(action='plan_sales_detail', metrics=['quantity', 'amount'], dimensions=['quarter'])
        for phrase in ('按季度', '每季度', '每个季度', '各季度', '各个季度', '逐季度', '分季度', '按季', '逐季', '按自然季度', '按四个季度'):
            question = f'今年{phrase}统计销量和销售额'
            with self.subTest(question=question):
                self.assertEqual(requested_report_dimensions(question), ('quarter',))
                validate_business_action(question, payload)
                for override in ({'dimensions': []}, {'dimensions': ['month']}, {'metrics': ['amount']}):
                    with self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(question, {**payload, **override})
        validate_business_action('今年按季度和客户汇总销量和销售额', {**payload, 'dimensions': ['quarter', 'customer']})
        self.assertEqual(requested_report_dimensions('这个季度销量和销售额'), ())
        validate_business_action('这个季度销量和销售额', {**payload, 'dimensions': []})
        payload = pin_report_dates(payload, '请把2025年按季度统计销量和销售额', now=NOW)
        self.assertEqual((payload['start_date'], payload['end_date_exclusive']), ('2025-01-01','2026-01-01'))

    def test_unsupported_composite_conditions_are_not_dropped(self):
        for question in ('今年按财务季度统计销量和销售额', '今年按季度统计销量和库存',
                         '今年每个季度销量最高的客户', '今年与去年按季度比较销售额',
                         '今年按季度和客户统计销量，并列出所有PO'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, dict(action='plan_sales_detail', metrics=['quantity', 'amount'], dimensions=['quarter']))

    def test_explicit_quarter_windows_keep_years_and_question_order(self):
        cases = (
            ('2025年第二季度和2024年第二季度销售额差多少', [('2025-04-01','2025-07-01'),('2024-04-01','2024-07-01')]),
            ('去年第二季度比前年第二季度销售额多多少', [('2025-04-01','2025-07-01'),('2024-04-01','2024-07-01')]),
            ('2025年Q2和Q1销售额比较', [('2025-04-01','2025-07-01'),('2025-01-01','2025-04-01')]),
            ('今年第一季度销售额', [('2026-01-01','2026-04-01')]),
            ('本季销售额', [('2026-07-01','2026-10-01')]),
            ('上一季度销售额', [('2026-04-01','2026-07-01')]),
            ('这个季度销售额同比', [('2026-07-01','2026-10-01'),('2025-07-01','2025-10-01')]),
            ('2025年第一季度销售额环比', [('2025-01-01','2025-04-01'),('2024-10-01','2025-01-01')]),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                windows = resolved_report_windows(question, now=NOW)
                self.assertEqual([(str(start), str(end)) for start, end in windows], expected)
                payload = pin_report_dates(dict(action='plan_sales_comparison' if len(expected) == 2 else 'plan_sales_detail',
                    customer='', metric='amount', start_date='2026-01-01', end_date_exclusive='2027-01-01'), question, now=NOW)
                self.assertEqual((payload['start_date'], payload['end_date_exclusive']), expected[0])
                if len(expected) == 2:
                    self.assertEqual((payload['compare_start_date'], payload['compare_end_date_exclusive']), expected[1])
        windows = resolved_report_windows('上一个季度与本季度销售额对比', now=datetime(2026,1,15))
        self.assertEqual(windows, [(date(2025,10,1),date(2026,1,1)),(date(2026,1,1),date(2026,4,1))])

    def test_ambiguous_quarter_date_requirements_fail_instead_of_trusting_model(self):
        for question in ('2025年第五季度销售额', '2025年一二季度销售额',
                         '2025年Q2的4月份销售额', '2025年和2024年第二季度销售额比较',
                         '本季度销售额同比和环比'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError) as ctx:
                resolved_report_windows(question, now=NOW)
            self.assertEqual(ctx.exception.code, 'query_clarification_needed')
        with self.assertRaises(ChangxiangAIQueryError):
            pin_report_dates(dict(action='plan_sales_detail'), '2025年Q1与Q2销售额分别是多少', now=NOW)
        self.assertEqual(resolved_report_windows('keycode Q1 出货次数', now=NOW), [])


if __name__ == '__main__':
    unittest.main()
