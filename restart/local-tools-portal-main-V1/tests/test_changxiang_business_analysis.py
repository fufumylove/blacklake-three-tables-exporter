from __future__ import annotations

import unittest
import json
from types import SimpleNamespace
from unittest.mock import patch

from portal_tools.changxiang_ai_query import business_reports as reports
from portal_tools.changxiang_ai_query.business_policy import validate_business_action
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
from tests import test_changxiang_business_reports as fixtures


class BusinessAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.source = fixtures.BusinessReportTests()
        self.source.setUp()

    def add(self, rid, day, lines, customer='C1', name='Sainsbury', currency='USD'):
        self.source.add(rid, day, lines, currency=currency)
        self.source.headers[-1].update(CustomerNo=customer, CustomerShortName=name)
        self.source.sales[-1]['CustomerNo'] = customer

    def query(self, **kwargs):
        payload = {'action': 'plan_sales_detail', 'customer': '', 'start_date': '2026-01-01',
                   'end_date_exclusive': '2026-09-10', **kwargs}
        return reports.business_report(self.source.reader(), payload, now=fixtures.NOW)

    def compare(self, **kwargs):
        return self.query(action='plan_sales_comparison', start_date='2025-01-01',
                          end_date_exclusive='2026-01-01', compare_start_date='2024-01-01',
                          compare_end_date_exclusive='2025-01-01', **kwargs)

    def test_multi_metrics_month_customer_never_cross_units_or_currencies(self):
        self.add('aug', '2026-08-01', [('K1', '3', '2', 'PCS')], currency='CNY')
        self.add('second', '2026-09-01', [('K2', '4', '3', 'SET')], customer='C2', name='Sainsbury')
        with patch.object(reports, '_detail_rows', wraps=reports._detail_rows) as reads:
            result = self.query(metrics=['quantity', 'amount', 'batch_count'], dimensions=['month', 'customer'])
        actual = {(r['month'], r['customer_id'], r['metric'], r['unit']): r['value'] for r in result.records}
        self.assertEqual(actual['2026-09', 'c1', '销量（计划数量）', 'PCS'], '15')
        self.assertEqual(actual['2026-09', 'c1', '销量（计划数量）', 'SET'], '2')
        self.assertEqual(actual['2026-09', 'c1', '销售金额', 'USD'], '95')
        self.assertEqual(actual['2026-08', 'c1', '销售金额', 'CNY'], '6')
        self.assertEqual(actual['2026-09', 'c1', '客户 PO 次数', '次'], '2')
        self.assertEqual(actual['2026-09', 'c2', '客户 PO 次数', '次'], '1')
        self.assertEqual({r['customer_id'] for r in result.records}, {'c1', 'c2'})
        self.assertTrue(all('plan_no' not in r and 'po' not in r for r in result.records))
        identities = [(call.args[1].table_name, call.args[2]) for call in reads.call_args_list]
        self.assertEqual(len(identities), len(set(identities)), 'multi-metric report must not repeat detail reads')

    def test_po_count_is_independent_of_unit_and_not_additive_across_months(self):
        self.add('aug', '2026-08-01', [('K1', '3', '2', 'PCS')])
        self.source.headers[-1]['CustomerContractNo'] = self.source.headers[0]['CustomerContractNo']
        result = self.query(metrics=['quantity', 'batch_count'], dimensions=['month'])
        counts = {r['month']: r['value'] for r in result.records if r['metric'] == '客户 PO 次数'}
        self.assertEqual(counts, {'2026-08': '1', '2026-09': '2'})
        self.assertIn('2 次', result.facts[1]['value'])
        self.assertTrue(any('不能相加' in warning for warning in result.warnings))

    def test_customer_ranking_retains_unit_specific_ties(self):
        self.add('tie', '2026-09-01', [('K3', '15', '1', 'PCS')], customer='C2', name='Other')
        result = self.query(action='plan_business_ranking', metrics=['quantity'], dimensions=['customer'], rank_metric='quantity', limit=1)
        self.assertEqual({(r['customer_id'], r['unit'], r['rank']) for r in result.records},
                         {('c1', 'PCS', '1'), ('c2', 'PCS', '1'), ('c1', 'SET', '1')})

    def test_ranking_extra_metrics_use_same_currency_partition(self):
        self.add('cny', '2026-09-02', [('K1', '100', '3', 'PCS')], currency='CNY')
        result = self.query(action='plan_business_ranking', metrics=['quantity', 'amount', 'batch_count'],
                            dimensions=['customer'], rank_metric='amount', limit=1)
        actual = {(r['ranking_unit'], r['metric'], r['unit']): r['value'] for r in result.records}
        self.assertEqual(actual['USD', '销量（计划数量）', 'PCS'], '15')
        self.assertEqual(actual['CNY', '销量（计划数量）', 'PCS'], '100')
        self.assertEqual(actual['USD', '客户 PO 次数', '次'], '2')
        self.assertEqual(actual['CNY', '客户 PO 次数', '次'], '1')

    def test_ascending_customer_and_legacy_product_ranking(self):
        self.add('small', '2026-09-01', [('K3', '1', '1', 'PCS')], customer='C2', name='Other')
        result = self.query(action='plan_business_ranking', metric='amount', dimensions=['customer'], rank_metric='amount', direction='asc', limit=1)
        self.assertEqual(result.records[0]['customer_id'], 'c2')
        old = self.query(action='plan_product_ranking', metric='amount', direction='asc', limit=1)
        self.assertEqual(old.records[0]['keycode'], 'K3')
        self.assertIn('不含没有有效采购计划', old.answer)

    def test_missing_prices_cannot_turn_multi_metric_or_comparison_into_partial_ranking(self):
        self.source.sales_lines('p1')[0]['SalesPrice'] = ''
        result = self.query(metrics=['quantity', 'amount'], dimensions=['customer'])
        self.assertEqual(result.verification_status, 'insufficient')
        self.assertFalse(result.records)
        self.source.sales_lines('2024')[0]['SalesPrice'] = ''
        self.assertFalse(self.compare(dimensions=['customer']).records)

    def test_unassigned_po_or_customer_identity_cannot_be_grouped_as_one(self):
        self.source.headers[0]['CustomerContractNo'] = 'PO-A/PO-B'
        self.assertEqual(self.query(metrics=['batch_count'], dimensions=['customer']).verification_status, 'insufficient')
        self.assertEqual(self.query(metrics=['quantity'], dimensions=['po']).verification_status, 'insufficient')
        self.source.headers[0].update(CustomerNo='', CustomerShortName='')
        with self.assertRaises(ChangxiangAIQueryError):
            self.query(metrics=['quantity'], dimensions=['customer'])

    def test_comparison_preserves_new_and_disappearing_entities_and_net_denominator(self):
        self.add('new', '2025-02-01', [('K2', '10', '4', 'PCS')])
        self.add('lost', '2024-02-01', [('K3', '10', '3', 'PCS')])
        result = self.compare(dimensions=['product'])
        rows = {r['keycode']: r for r in result.records}
        self.assertEqual(rows['K1']['difference'], '20')
        self.assertEqual(rows['K2']['difference'], '40')
        self.assertEqual(rows['K2']['previous'], '无记录')
        self.assertEqual(rows['K2']['contribution'], '133.33%')
        self.assertEqual(rows['K3']['difference'], '-30')
        self.assertEqual(rows['K3']['current'], '无记录')
        self.assertEqual(rows['K3']['contribution'], '-100.00%')
        self.assertEqual(result.facts[0]['value'], '30')
        worst = self.compare(dimensions=['product'], direction='asc', change_filter='decrease', limit=1)
        self.assertEqual(worst.records[0]['keycode'], 'K3')
        self.assertEqual(worst.records[0]['contribution'], '-100.00%')

    def test_missing_whole_currency_period_is_not_entity_zero(self):
        self.add('newcurrency', '2025-02-01', [('K4', '3', '4', 'PCS')], currency='CNY')
        result = self.compare(dimensions=['product'], direction='desc', change_filter='increase', limit=1)
        cny = next(r for r in result.records if r['currency'] == 'CNY')
        self.assertEqual(cny['difference'], '无法确定')
        self.assertEqual(result.verification_status, 'insufficient')
        self.assertIn('期间缺失', cny['contribution'])

    def test_zero_net_difference_has_no_contribution_percentage(self):
        self.add('lost', '2024-02-01', [('K2', '10', '2', 'PCS')])
        result = self.compare(dimensions=['product'])
        self.assertTrue(all('净差额为零' in r['contribution'] for r in result.records))
        self.assertEqual(result.facts[0]['value'], '0')

    def test_no_decline_returns_explicit_empty_direction_not_smallest_growth(self):
        result = self.compare(dimensions=['product'], change_filter='decrease', direction='asc', limit=1)
        self.assertFalse(result.records)
        self.assertIn('没有符合该增减方向', result.answer)

    def test_total_comparison_marks_missing_currency_period_insufficient(self):
        self.add('cny-only-current', '2025-05-01', [('K3', '3', '2', 'PCS')], currency='CNY')
        result = self.compare()
        currencies = {r['currency']: r for r in result.records}
        self.assertEqual(result.verification_status, 'insufficient')
        self.assertEqual(currencies['CNY']['previous'], '无记录')
        self.assertEqual(currencies['CNY']['difference'], '无法确定')
        self.assertNotEqual(currencies['USD']['difference'], '无法确定')

    def test_new_contracts_reject_silent_conflicts_or_ignored_fields(self):
        for kwargs in ({'metrics': ['quantity', 'amount'], 'metric': 'amount'},
                       {'metrics': ['quantity', 'quantity']}, {'metrics': []},
                       {'dimensions': ['month', 'customer'], 'group_by': 'customer'},
                       {'dimensions': ['supplier']}, {'dimensions': ['month', 'customer', 'product', 'po']},
                       {'action': 'plan_business_ranking', 'dimensions': ['customer'], 'rank_metric': 'amount', 'metric': 'quantity'},
                       {'action': 'plan_business_ranking', 'dimensions': ['customer'], 'rank_metric': 'quantity', 'direction': []}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ChangxiangAIQueryError): self.query(**kwargs)
        for kwargs in ({'dimensions': ['month', 'customer']}, {'dimensions': ['customer'], 'metrics': ['batch_count']},
                       {'dimensions': ['product'], 'metrics': ['quantity', 'amount']}, {'direction': 'asc'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ChangxiangAIQueryError): self.compare(**kwargs)

    def test_customer_quantity_comparison_is_allowed_without_changing_amount_comparison(self):
        quantity = self.compare(dimensions=['customer'], metrics=['quantity'])
        self.assertEqual(quantity.records[0]['unit'], 'PCS')
        self.assertEqual(quantity.records[0]['difference'], '0')
        self.assertNotIn('currency', quantity.records[0])
        amount = self.compare(dimensions=['customer'], metric='amount')
        self.assertEqual(amount.records[0]['currency'], 'USD')
        self.assertEqual(amount.records[0]['difference'], '20')

    def test_real_agent_entry_uses_new_actions_without_extra_queries_or_model_arithmetic(self):
        from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
        cases = (
            ('今年按月份和客户汇总销量和销售额',
             {'action':'plan_sales_detail','metrics':['quantity','amount'],'dimensions':['month','customer']}),
            ('今年销售额最高的客户是谁',
             {'action':'plan_business_ranking','metric':'amount','dimensions':['customer'],'rank_metric':'amount','limit':1}),
            ('今年销售额最高的客户是谁',
             {'action':'plan_business_ranking','dimensions':['customer'],'rank_metric':'amount','limit':1}),
            ('今年销售额前3名的客户是谁',
             {'action':'plan_business_ranking','dimensions':['customer'],'rank_metric':'amount','limit':3}),
            ('2025年的销售额和2024年相比，按产品列出差额贡献',
             {'action':'plan_sales_comparison','dimensions':['product'],'metric':'amount',
              'start_date':'2025-01-01','end_date_exclusive':'2026-01-01',
              'compare_start_date':'2024-01-01','compare_end_date_exclusive':'2025-01-01'}),
        )
        for question, action in cases:
            with self.subTest(question=question):
                calls = []
                def create(**kwargs):
                    calls.append(kwargs)
                    return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                        content=json.dumps({'customer':'', **action})))])
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                agent = DeepSeekGeneralQueryAgent('/unused', api_key='fake', base_url='', model='deepseek-v4-pro',
                            reader_factory=lambda _:self.source.reader(), client_factory=lambda **_:client)
                result = agent.answer(question, now=fixtures.NOW)
                self.assertEqual(result.intent, action['action'])
                self.assertTrue(result.records)
                self.assertEqual(len(calls), 1)

    def test_rank_metric_default_does_not_override_explicit_metrics(self):
        base = {'action': 'plan_business_ranking', 'dimensions': ['customer'], 'rank_metric': 'amount', 'limit': 1}
        result = self.query(**base)
        self.assertEqual({r['metric'] for r in result.records}, {'销售金额'})
        for explicit in ({'metric': 'quantity'}, {'metrics': ['quantity']}, {'metrics': []}):
            with self.subTest(explicit=explicit), self.assertRaises(ChangxiangAIQueryError):
                self.query(**base, **explicit)
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action('今年客户销量和销售额，按销售额排名', base)
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action('今年销量最高的客户', base)


class BusinessAnalysisPolicyTests(unittest.TestCase):
    def test_quantity_change_ranking_cannot_drop_metric_dimension_direction_or_count(self):
        for word, direction, change_filter, dimension, label in (
            ('增长', 'desc', 'increase', 'customer', '客户'),
            ('下降', 'asc', 'decrease', 'product', '产品'),
        ):
            question = f'2025年比2024年销量{word}最多的前三名{label}'
            payload = {'action': 'plan_sales_comparison', 'metric': 'quantity',
                       'dimensions': [dimension], 'direction': direction,
                       'change_filter': change_filter, 'limit': 3}
            with self.subTest(question=question):
                validate_business_action(question, payload)
                for override in ({'metric': 'amount'}, {'dimensions': []},
                                 {'dimensions': ['product' if dimension == 'customer' else 'customer']},
                                 {'direction': 'asc' if direction == 'desc' else 'desc'},
                                 {'change_filter': 'all'}, {'limit': 1}):
                    with self.subTest(override=override), self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(question, {**payload, **override})

    def test_quantity_superlative_without_n_means_top_one_and_keeps_all_ties(self):
        for word, direction, change_filter in (
            ('增长', 'desc', 'increase'), ('增加', 'desc', 'increase'),
            ('下降', 'asc', 'decrease'), ('减少', 'asc', 'decrease'),
        ):
            question = f'2025年比2024年销量{word}最多的客户是谁'
            payload = {'action': 'plan_sales_comparison', 'metric': 'quantity', 'dimensions': ['customer'],
                       'direction': direction, 'change_filter': change_filter, 'limit': 1}
            with self.subTest(word=word):
                validate_business_action(question, payload)
                for limit in (None, 10):
                    invalid = dict(payload)
                    if limit is None:
                        invalid.pop('limit')
                    else:
                        invalid['limit'] = limit
                    with self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(question, invalid)

    def test_quantity_all_entity_changes_do_not_invent_filters_or_truncation(self):
        payload = {'action': 'plan_sales_comparison', 'metric': 'quantity', 'dimensions': ['product']}
        question = '2025年比2024年按产品列出销量差额贡献，增长和下降都要'
        validate_business_action(question, payload)
        for override in ({'change_filter': 'increase'}, {'change_filter': 'decrease'}, {'limit': 10}, {'dimensions': []}):
            with self.subTest(override=override), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, {**payload, **override})

    def test_explicit_ranking_count_and_bottom_direction_cannot_be_changed(self):
        base = {'action': 'plan_business_ranking', 'metrics': ['amount'], 'dimensions': ['customer'], 'rank_metric': 'amount'}
        for question, limit, direction in (
            ('今年销售额前3名的客户是谁？', 3, 'desc'),
            ('今年销售额前十名的客户是谁？', 10, 'desc'),
            ('今年销售额倒数三名的客户是谁？', 3, 'asc'),
            ('今年销售额后两名的客户是谁？', 2, 'asc'),
        ):
            with self.subTest(question=question):
                validate_business_action(question, {**base, 'limit': limit, 'direction': direction})
                for override in ({'limit': 1}, {'limit': str(limit)}, {'direction': 'desc' if direction == 'asc' else 'asc'}):
                    with self.assertRaises(ChangxiangAIQueryError) as ctx:
                        validate_business_action(question, {**base, 'limit': limit, 'direction': direction, **override})
                    self.assertEqual(ctx.exception.code, 'agent_contract_mismatch')

    def test_increase_decrease_entity_filter_without_superlative(self):
        base = {'action': 'plan_sales_comparison', 'metric': 'amount', 'dimensions': ['customer']}
        for word, change_filter in (('下降', 'decrease'), ('增加', 'increase')):
            question = f'2025年比2024年销售额{word}的客户有哪些？'
            with self.subTest(question=question):
                validate_business_action(question, {**base, 'change_filter': change_filter})
                for override in ({'change_filter': 'all'}, {'dimensions': []}, {'limit': 10}):
                    with self.assertRaises(ChangxiangAIQueryError) as ctx:
                        validate_business_action(question, {**base, 'change_filter': change_filter, **override})
                    self.assertEqual(ctx.exception.code, 'agent_contract_mismatch')
        # A named customer's aggregate difference is not an entity filter.
        validate_business_action('客户 Sainsbury 2025年比2024年销售额下降多少？',
                                 {**base, 'dimensions': [], 'customer': 'Sainsbury'})
        for question in ('2025年比2024年按客户列出销售额差异',
                         '2025年比2024年销售额增加和下降的客户分别有哪些？'):
            with self.subTest(question=question):
                validate_business_action(question, {**base, 'change_filter': 'all'})
                with self.assertRaises(ChangxiangAIQueryError):
                    validate_business_action(question, {**base, 'change_filter': 'increase'})

    def test_unsupported_groups_and_product_name_filters_are_not_silently_dropped(self):
        payload = {'action': 'plan_sales_detail', 'metrics': ['quantity', 'amount'], 'dimensions': []}
        for question in ('今年每周销量和销售额',
                         '今年按国家统计销量和销售额', '今年按产品名称统计销量和销售额',
                         '今年产品名称包含饭盒的销量和销售额', '今年名为饭盒的产品销量和销售额'):
            with self.subTest(question=question):
                with self.assertRaises(ChangxiangAIQueryError) as ctx:
                    validate_business_action(question, payload)
                self.assertEqual(ctx.exception.code, 'query_clarification_needed')
        validate_business_action('这个季度销量和销售额', payload)
        validate_business_action('最近7天销量和销售额', payload)

    def test_legacy_and_array_grouping_both_keep_requested_po_and_keycode(self):
        for question in ('今年按产品统计销量，并列出所有PO', '今年按产品统计销量，把PO号和Keycode都列出来'):
            with self.subTest(question=question):
                for payload in ({'metric': 'quantity', 'group_by': 'product'},
                                {'metrics': ['quantity'], 'dimensions': ['product']}):
                    with self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(question, {'action': 'plan_sales_detail', **payload})
                validate_business_action(question, {'action': 'plan_sales_detail', 'metrics': ['quantity'], 'dimensions': ['product', 'po']})
        validate_business_action('今年销量，把PO号和Keycode都列出来', {'action': 'plan_sales_detail', 'metric': 'quantity', 'group_by': 'detail'})

    def test_quantity_synonyms_cannot_use_sales_order_aggregate(self):
        for expression in ('销售数量', '销售件数', '卖出多少', '卖了多少', '售出多少'):
            question = f'今年{expression}按客户汇总'
            with self.subTest(question=question):
                with self.assertRaises(ChangxiangAIQueryError) as ctx:
                    validate_business_action(question, {'action': 'aggregate', 'table': 'SalesOrders'})
                self.assertEqual(ctx.exception.code, 'business_route_required')
                validate_business_action(question, {'action': 'plan_sales_detail', 'metric': 'quantity', 'group_by': 'customer'})

    def test_complete_multi_metric_grouping_must_not_be_reduced(self):
        question = '今年按月份和客户汇总销量、销售额和出货次数'
        payload = {'action': 'plan_sales_detail', 'metrics': ['quantity', 'amount', 'batch_count'], 'dimensions': ['month', 'customer']}
        validate_business_action(question, payload)
        for override in ({'metrics': ['amount']}, {'dimensions': ['customer']}, {'dimensions': ['month']}):
            with self.assertRaises(ChangxiangAIQueryError): validate_business_action(question, {**payload, **override})

    def test_customer_ranking_and_ascending_product_contracts(self):
        validate_business_action('今年销售额最高的客户', {'action':'plan_business_ranking','metric':'amount','dimensions':['customer'],'rank_metric':'amount'})
        validate_business_action('今年销售额最低的产品', {'action':'plan_product_ranking','metric':'amount','direction':'asc'})
        validate_business_action('今年客户销量和销售额，按销售额排名', {'action':'plan_business_ranking','metrics':['quantity','amount'],'dimensions':['customer'],'rank_metric':'amount'})

    def test_contribution_requires_correct_dimension_and_direction(self):
        question = '对比2025年与2024年的销售额，哪个客户下降最多？'
        payload = {'action':'plan_sales_comparison','metric':'amount','dimensions':['customer'],'direction':'asc','change_filter':'decrease','limit':1}
        validate_business_action(question, payload)
        for override in ({'dimensions':[]}, {'direction':'desc'}, {'change_filter':'all'}):
            with self.assertRaises(ChangxiangAIQueryError): validate_business_action(question, {**payload,**override})

    def test_unsupported_compound_question_is_explicitly_clarified(self):
        for question in ('今年销量以及库存是多少', '今年销售额和毛利是多少',
                         '今年按业务员汇总销售额', '2025年和2024年的销售额差多少并解释原因',
                         '最近一个交期产品数量和销售额', '今年客户销量和销售额排名',
                         '今年销量最高的客户和产品分别是哪些',
                         '今年每个月销量最高的产品是什么', '今年销量最高的产品以及最近一个交期产品',
                         '2025年与2024年哪个客户销售额降幅最大'):
            with self.subTest(question=question):
                with self.assertRaises(ChangxiangAIQueryError) as ctx:
                    validate_business_action(question, {'action':'plan_sales_detail','metric':'amount'})
                self.assertEqual(ctx.exception.code, 'query_clarification_needed')


if __name__ == '__main__':
    unittest.main()
