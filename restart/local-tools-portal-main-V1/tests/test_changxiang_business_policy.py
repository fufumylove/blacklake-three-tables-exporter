from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from portal_tools.changxiang_ai_query.business_policy import (
    PURCHASE_PLAN_POLICY_VERSION, explicit_report_identifiers,
    requires_purchase_plan_report, validate_business_action,
)
from portal_tools.changxiang_ai_query.context import _compact_context, _approved_numeric_tokens
from portal_tools.changxiang_ai_query.service import (
    ChangxiangAIQueryError, ChangxiangAIQueryService, DeepSeekIntentParser, QueryIntent,
)
from tests.test_changxiang_ai_query import _FakeReader, _module


class ChangxiangBusinessPolicyTests(unittest.TestCase):
    def test_default_business_language_bypasses_old_model_intents(self):
        parser = DeepSeekIntentParser(api_key='', base_url='', model='')
        for question in (
            'keycode为43751136的产品到现在一共出了多少次货？',
            '这个产品出过多少', '最近发货数量', '这批货走了几票',
            'TARGET 最近实际出运了多少货', '今年累计销售',
            '营业额最高的产品', '最近交期是哪天', '未来7天交货日期',
            '最近出获了几票', '每个月的销售额分别多少',
        ):
            with self.subTest(question=question):
                self.assertTrue(requires_purchase_plan_report(question))
                self.assertEqual(parser.parse(question).intent, 'general_database_agent')

    def test_explicit_documents_and_contract_metrics_keep_their_source(self):
        for question in ('出运单INV-100对应提单号', '最近三个月出运单金额',
                         '出运单 IV123 的销售额是多少？', '销售合同 SO123 的货值是多少？',
                         '销售合同 SO123 的未出货数量是多少？',
                         '销售合同金额按订单日期统计', '供应商采购合同交期',
                         'PO265571里面哪些产品', '昨天仓库出货的送货单'):
            self.assertFalse(requires_purchase_plan_report(question), question)

    def test_generic_actions_cannot_bypass_default_definition(self):
        for action in ('plan', 'query', 'aggregate', 'detail'):
            with self.subTest(action=action), self.assertRaises(ChangxiangAIQueryError) as ctx:
                validate_business_action('43751136出了多少次货', {'action': action, 'table': 'Shipments'})
            self.assertEqual(ctx.exception.code, 'business_route_required')
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action('帮我看看这个产品情况', {'action': 'query', 'table': 'Shipments'})
        validate_business_action('出运单状态是什么', {'action': 'query', 'table': 'Shipments'})
        for question in ('出运单 IV123 的销售额是多少', '销售合同 SO123 的货值是多少', 'keycode 43751136 的库存有多少'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError) as ctx:
                validate_business_action(question, {'action':'plan_sales_detail','metric':'amount'})
            self.assertEqual(ctx.exception.code, 'agent_contract_mismatch')
        with self.assertRaises(ChangxiangAIQueryError) as ctx:
            validate_business_action('这个产品出货次数和对应发票是什么', {'action':'plan_fulfillment_history'})
        self.assertEqual(ctx.exception.code, 'query_clarification_needed')

    def test_report_preserves_metric_identifier_and_month_grouping(self):
        question = 'keycode 为 43751136 每个月的销售额'
        payload = {'action': 'plan_sales_detail', 'metric': 'amount', 'group_by': 'month', 'keycode': '43751136'}
        validate_business_action(question, payload)
        for override in ({'metric': 'quantity'}, {'keycode': ''}, {'group_by': 'detail'}):
            with self.subTest(override=override), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, {**payload, **override})
        self.assertEqual(explicit_report_identifiers('列出所有PO和Keycode'), {})
        self.assertEqual(explicit_report_identifiers('PO 21964864的销量'), {'po': '21964864'})

    def test_report_cannot_ignore_explicit_groups_or_change_ranking_dimension(self):
        for group, question in (('customer', '今年各客户销售额'), ('product', '按产品汇总今年销量'), ('po', '每个客户PO分别出货几次')):
            payload = {'action':'plan_sales_detail', 'metric':'batch_count' if group == 'po' else 'amount' if group == 'customer' else 'quantity', 'group_by':group}
            validate_business_action(question, payload)
            with self.subTest(group=group), self.assertRaises(ChangxiangAIQueryError) as ctx:
                validate_business_action(question, {**payload, 'group_by':'detail'})
            self.assertEqual(ctx.exception.code, 'agent_contract_mismatch')
        for question in ('今年销售额最高的客户', '哪个客户今年销量最高', '今年销售额最低的产品'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError) as ctx:
                validate_business_action(question, {'action':'plan_product_ranking','metric':'amount'})
            self.assertEqual(ctx.exception.code, 'agent_contract_mismatch')

    def test_legacy_fulfillment_intent_calls_purchase_plan_report(self):
        service = ChangxiangAIQueryService('/unused', reader_factory=lambda _: 'reader')
        with patch('portal_tools.changxiang_ai_query.business_reports.business_report', return_value='safe') as report:
            self.assertEqual(service.answer(QueryIntent('shipment_history', '43751136'), now=datetime(2026, 9, 14)), 'safe')
        payload = report.call_args.args[1]
        self.assertEqual(payload['action'], 'plan_fulfillment_history')
        self.assertEqual(payload['keycode'], '43751136')
        self.assertEqual(payload['scope'], 'history')
        for name in ('shipment_recent', 'shipment_schedule', 'customer_shipment_summary', 'next_delivery', 'delivery_window'):
            with self.subTest(name=name), self.assertRaises(ChangxiangAIQueryError) as ctx:
                service.answer(QueryIntent(name), now=datetime(2026, 9, 14))
            self.assertEqual(ctx.exception.code, 'business_route_required')

    def test_fulfillment_count_retains_its_existing_quantity_detail_capability(self):
        question = 'Keycode43751136到现在一共出了多少次货？请列客户PO、采购计划和数量。'
        base = {'action': 'plan_fulfillment_history', 'customer': '',
                'keycodes': ['43751136'], 'scope': 'history'}
        for fields in ({}, {'metric': 'batch_count'}, {'group_by': 'detail'},
                       {'metric': 'batch_count', 'group_by': 'detail'}):
            with self.subTest(fields=fields):
                validate_business_action(question, {**base, **fields})
        for group in ('month', 'quarter', 'customer', 'product', 'po'):
            with self.subTest(group=group), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, {**base, 'metric': 'batch_count', 'group_by': group})
        for fields in ({'metric': 'amount'}, {'metric': 'quantity'},
                       {'metrics': ['batch_count'], 'dimensions': []},
                       {'action': 'plan_sales_detail', 'metric': 'batch_count'}):
            with self.subTest(fields=fields), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, {**base, **fields})
        for suffix in ('销售额也列出来', '每个月分别统计', '按客户分别统计', '按产品分别统计'):
            with self.subTest(suffix=suffix), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question + suffix, base)
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action('Keycode43751136和43756353分别出了多少次货？请列数量。',
                                     {**base, 'keycodes': ['43751136', '43756353']})

    def test_explicit_plan_listing_cannot_be_replaced_with_aggregates(self):
        base = {'action': 'plan_sales_detail', 'customer': '', 'keycodes': ['43751136'],
                'scope': 'history', 'metrics': ['quantity', 'batch_count']}
        for verb in ('请列', '列一下', '列出', '给我列'):
            question = f'Keycode43751136到现在一共出了多少次货？{verb}客户PO、采购计划和数量。'
            for dimensions in ([], ['po'], ['po', 'product']):
                with self.subTest(verb=verb, dimensions=dimensions), self.assertRaises(ChangxiangAIQueryError):
                    validate_business_action(question, {**base, 'dimensions': dimensions})
        for verb in ('请列', '列一下'):
            with self.subTest(verb=verb), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(f'Keycode43751136累计销量是多少？{verb}客户PO。',
                                         {**base, 'metrics': ['quantity'], 'dimensions': []})
        # Counts grouped by PO omit plan identities even though they retain PO.
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action('Keycode43751136累计出货次数，请列采购计划。',
                                     {'action': 'plan_fulfillment_history', 'customer': '',
                                      'keycode': '43751136', 'metric': 'batch_count', 'group_by': 'po'})

    def test_plan_reporting_basis_is_not_a_request_for_individual_plan_records(self):
        payload = {'action': 'plan_sales_detail', 'customer': '', 'metrics': ['quantity'],
                   'dimensions': ['month'], 'scope': 'period', 'start_date': '2026-01-01',
                   'end_date_exclusive': '2026-10-01'}
        for question in ('今年每个月的销量，请列出采购计划口径的汇总数',
                         '今年的销量，请列出按采购计划交货日期汇总的月度数量',
                         '今年每个月的销量，请列一下采购计划交期口径的汇总数'):
            with self.subTest(question=question):
                validate_business_action(question, payload)
        for listing in ('请列采购计划', '请列采购计划编号', '列一下采购计划号和数量',
                        '请列采购计划的明细', '列出采购计划清单', '逐笔列出采购计划的数量',
                        '请列每个采购计划的数量', '把采购计划列出来'):
            with self.subTest(listing=listing), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action('今年的销量，' + listing, payload)

    def test_fulfillment_count_and_quantity_detail_execute_once_and_preserve_evidence(self):
        import json
        from decimal import Decimal
        from types import SimpleNamespace
        from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
        from tests.test_changxiang_business_reports import BusinessReportTests, NOW

        fixture = BusinessReportTests()
        fixture.setUp()
        fixture.add('same-po', '2026-09-04', [('K1', '7', '5', 'PCS')])
        fixture.headers[-1]['CustomerContractNo'] = 'POp1'
        fixture.add('sets', '2026-09-05', [('K1', '2', '5', 'SET')])
        # Use the real user identifier without introducing any live data.
        for header in fixture.headers:
            for line in fixture.lines(header['rid']):
                if line['ItemNo'] == 'K1':
                    line['ItemNo'] = '43751136'
        calls = []
        payload = {'action': 'plan_fulfillment_history', 'customer': '', 'keycodes': ['43751136'],
                   'metric': 'batch_count', 'group_by': 'detail', 'scope': 'history'}
        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        agent = DeepSeekGeneralQueryAgent('/unused', api_key='fake', base_url='', model='deepseek-v4-pro',
                                         reader_factory=lambda _: fixture.reader(), client_factory=lambda **_: client)
        result = agent.answer('Keycode43751136到现在一共出了多少次货？请列客户PO、采购计划和数量。', now=NOW)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.facts[0]['value'], '5 次')
        self.assertIn('42 PCS', result.facts[-1]['value'])
        self.assertIn('2 SET', result.facts[-1]['value'])
        self.assertEqual(result.record_count, 6)
        self.assertEqual({row['plan_no'] for row in result.records}, {'2024', '2025', 'p1', 'p2', 'same-po', 'sets'})
        self.assertEqual(sum(row['po'] == 'POp1' for row in result.records), 2)
        for row in result.records:
            self.assertTrue(all(row[field] for field in ('customer', 'po', 'plan_no', 'keycode', 'unit', 'value')))
            self.assertEqual(row['keycode'], '43751136')
            self.assertTrue(Decimal(row['value']).is_finite())
            self.assertGreater(Decimal(row['value']), 0)
        self.assertTrue({'po', 'plan_no', 'keycode', 'value', 'unit'} <= {column['key'] for column in result.record_columns})
        self.assertEqual(next(column['label'] for column in result.record_columns if column['key'] == 'value'), '计划数量')

    def test_old_answer_cannot_reintroduce_retired_source_or_numeric_filter(self):
        messages = [
            {'role':'user','content':'keycode 43751136出了多少次货'},
            {'role':'assistant','content':'Shipments完成出货次数为0', 'result': {'query_filters':['客户999'], 'records':[]}},
        ]
        context = _compact_context(messages)
        self.assertIn('43751136', context)
        self.assertNotIn('Shipments', context)
        self.assertNotIn('客户999', context)
        self.assertNotIn('999', _approved_numeric_tokens('说错了，是21964864', messages))
        messages[-1]['result']['business_policy_version'] = PURCHASE_PLAN_POLICY_VERSION
        messages[-1]['context_excluded'] = True
        self.assertNotIn('Shipments', _compact_context(messages))

    def test_stock_matches_compound_keycode_but_never_prefix(self):
        module = _module('Stock', generation='v1', activated_at=1_800_000_000)
        rows = [{'rid':'r1','sid':'s1','ItemNo':'43751136（72790618*4A）','QTY':'5','Warehouse':'A'},
                {'rid':'r1','sid':'s2','ItemNo':'43751136（72790618*8A）','QTY':'7','Warehouse':'A'}]
        reader = _FakeReader([module], {'Stock':rows}, {})
        service = ChangxiangAIQueryService('/unused', reader_factory=lambda _: reader)
        answer = service.answer(QueryIntent('stock_lookup','43751136'), now=datetime(2026,9,14))
        self.assertEqual(answer.facts[0]['value'], '12')
        answer = service.answer(QueryIntent('stock_lookup','4375113'), now=datetime(2026,9,14))
        self.assertIn('无法确定', answer.answer)
        rows.append({'rid':'r2','ItemNo':'X123（72790618）','QTY':'100','Warehouse':'A'})
        with self.assertRaises(ChangxiangAIQueryError) as ctx:
            service.answer(QueryIntent('stock_lookup','72790618'), now=datetime(2026,9,14))
        self.assertEqual(ctx.exception.code, 'source_ambiguous')
