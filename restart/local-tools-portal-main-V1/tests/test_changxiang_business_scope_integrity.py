"""Original business conditions survive model planning and complete execution."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from portal_tools.changxiang_ai_query.business_policy import (
    comparison_order_controls, explicit_report_identifier_sets, report_customer_scope,
    validate_business_action,
)
from portal_tools.changxiang_ai_query.business_reports import _validated, business_report, pin_report_dates, resolved_report_windows
from portal_tools.changxiang_ai_query.compound_plan import needs_compound_plan, validate_compound_plan
from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
from tests import test_changxiang_business_reports as fixtures

NOW = fixtures.NOW


class BusinessScopeIntegrityTests(unittest.TestCase):
    setUp = fixtures.BusinessReportTests.setUp
    add = fixtures.BusinessReportTests.add
    reader = fixtures.BusinessReportTests.reader
    lines = fixtures.BusinessReportTests.lines
    sales_lines = fixtures.BusinessReportTests.sales_lines

    def payload(self, **overrides):
        return dict(action='plan_sales_detail', customer='Sainsbury', metric='quantity',
                    start_date='2026-01-01', end_date_exclusive='2026-09-10', **overrides)

    def agent_answer(self, question, payload):
        for (_, parent), wrapper in self.details.items():
            for table in wrapper['detail_payload']['dataset']['data'].values():
                if isinstance(table['data'], list):
                    for row in table['data']: row['pid'] = parent
        self.calls = []
        def create(**kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        agent = DeepSeekGeneralQueryAgent('/unused', api_key='fixture', base_url='', model='fixture',
            reader_factory=lambda _: self.reader(), client_factory=lambda **_: client)
        return agent.answer(question, now=NOW)

    def test_single_customer_cannot_be_dropped_or_replaced_by_model(self):
        self.add('other', '2026-09-05', [('K9', '100', '1', 'PCS')])
        self.headers[-1].update(CustomerNo='C2', CustomerShortName='TARGET')
        self.sales[-1]['CustomerNo'] = 'C2'
        for customer in ('', 'TARGET', 'C1'):
            with self.subTest(customer=customer), self.assertRaises(ChangxiangAIQueryError) as error:
                self.agent_answer('今年 Sainsbury 销量是多少？', {**self.payload(), 'customer': customer})
            self.assertEqual(error.exception.code, 'agent_contract_mismatch')
        answer = self.agent_answer('今年 Sainsbury 销量是多少？', self.payload())
        self.assertEqual(answer.verification_status, 'verified')
        self.assertIn('15 PCS', answer.answer)
        self.assertNotIn('115 PCS', answer.answer)
        self.assertLess(len(str(self.calls[0]['messages'])), 3000)

    def test_model_cannot_add_customer_to_original_all_customer_scope(self):
        for question in ('今年销量是多少？', '今年全部客户的销量是多少？'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError):
                self.agent_answer(question, self.payload())

    def test_customer_alias_ambiguity_is_not_a_fuzzy_union(self):
        self.headers[0].update(CustomerNo='C2', CustomerShortName='Sainsbury Other')
        self.sales[0]['CustomerNo'] = 'C2'
        with self.assertRaises(ChangxiangAIQueryError) as error:
            self.agent_answer('今年 Sains 销量是多少？', {**self.payload(), 'customer': 'Sains'})
        self.assertEqual(error.exception.code, 'source_ambiguous')
        self.assertEqual(report_customer_scope('今年沃尔玛的销量是多少'), '沃尔玛')
        self.assertEqual(report_customer_scope('客户名称为沃尔玛的销量'), '沃尔玛')
        self.assertEqual(report_customer_scope('每个月的销售额'), '')
        self.assertEqual(report_customer_scope('今年 Sainsbury 和去年相比的销售额差多少？'), 'sainsbury')
        self.assertEqual(report_customer_scope('今年KeycodeK1的销量'), '')
        self.assertEqual(report_customer_scope('今年 Porter 的销量'), 'porter')
        self.assertEqual(report_customer_scope('今年 Blackcat8 的销量'), 'blackcat8')
        self.assertEqual(report_customer_scope('今年销量按产品 desc 排序'), '')
        self.assertEqual(report_customer_scope('2025年Q2 KMART 的销量是多少？'), 'kmart')
        self.assertEqual(report_customer_scope('今年Q2比去年Q2 KMART的销售额差多少'), 'kmart')

    def test_identifier_collections_are_complete_and_do_not_consume_dates(self):
        for text in ('Keycode K1 和 K2', 'keycode K1、K2', 'keycode K1，K2',
                     'Keycode K1 与 Keycode K2', 'K1这个Keycode和K2这个Keycode'):
            with self.subTest(text=text):
                self.assertEqual(set(explicit_report_identifier_sets(text)['keycode']), {'k1', 'k2'})
        self.assertEqual(explicit_report_identifier_sets('Keycode K1，2025年销量')['keycode'], ('k1',))
        self.assertEqual(explicit_report_identifier_sets('PO 123/456')['po'], ('123/456',))
        self.assertEqual(report_customer_scope('今年 Sainsbury 的 Keycode K1 和 K2 分别销量'), 'sainsbury')

    def test_product_collection_grammar_cannot_become_a_customer_filter(self):
        phrases = ('分别', '各自', '两款', '这两款产品', '两款产品分别', '这两个产品各自',
                   '各款', '每款产品', '各自合计', '分别统计', '总计', '合计', '这两者')
        payload = dict(action='plan_sales_detail', customer='', metric='quantity',
                       keycodes=['43754205', '43756353'], dimensions=['product'])
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                question = f'2026年9月 Keycode43754205 和 43756353 {phrase}的销量是多少？'
                self.assertEqual(report_customer_scope(question), '')
                self.assertEqual(set(explicit_report_identifier_sets(question)['keycode']), {'43754205','43756353'})
                validate_business_action(question, payload)
                with self.assertRaises(ChangxiangAIQueryError):
                    validate_business_action(question, dict(payload, customer=phrase))

    def test_collection_grammar_keeps_real_chinese_and_english_customer_constraints(self):
        payload = dict(action='plan_sales_detail', metric='quantity', keycodes=['K1','K2'], dimensions=['product'])
        for label, customer in [('Sainsbury', 'Sainsbury'), ('沃尔玛', '沃尔玛'),
                                ('客户名称为沃尔玛', '沃尔玛'), ('客户名称为分别', '分别'),
                                ('各自商贸', '各自商贸'), ('两款贸易', '两款贸易')]:
            with self.subTest(customer=label):
                question = f'今年 Keycode K1 和 K2，{label}的销量是多少？'
                self.assertEqual(report_customer_scope(question), customer.casefold())
                validate_business_action(question, dict(payload, customer=customer))
                for wrong_customer in ('', 'TARGET'):
                    with self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(question, dict(payload, customer=wrong_customer))
        question = '今年 Sainsbury Keycode K1 和 K2 分别的销量是多少？'
        self.assertEqual(report_customer_scope(question), 'sainsbury')
        validate_business_action(question, dict(payload, customer='Sainsbury'))
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action(question, dict(payload, customer=''))

    def test_real_collection_wording_executes_each_product_without_customer_guess(self):
        self.add('one', '2026-09-04', [('43754205', '11', '1', 'PCS')])
        self.add('two', '2026-09-05', [('43756353', '17', '1', 'PCS')])
        self.headers[-1].update(CustomerNo='C2', CustomerShortName='TARGET')
        self.sales[-1]['CustomerNo'] = 'C2'
        question = '2026年9月 Keycode43754205 和 43756353 分别的销量是多少？'
        answer = self.agent_answer(question, dict(action='plan_sales_detail', customer='', metric='quantity',
                                                 keycodes=['43754205','43756353'], dimensions=['product']))
        self.assertEqual(answer.verification_status, 'verified')
        self.assertEqual({(row['keycode'], row['unit'], row['value']) for row in answer.records},
                         {('43754205','PCS','11'), ('43756353','PCS','17')})

    def test_compact_collection_and_english_operation_words_keep_product_grouping(self):
        questions = ('今年 Keycode K1、K2各自的销量是多少？',
                     '今年 Keycode K1 和 K2 这两款分别的销量是多少？',
                     '今年 Keycode K1 和 K2 separately 的销量是多少？',
                     '今年 Keycode K1 和 K2 by product 的销量是多少？')
        payload = dict(action='plan_sales_detail', metric='quantity', keycodes=['K1','K2'], dimensions=['product'])
        for question in questions:
            for customer in ('', 'Sainsbury'):
                with self.subTest(question=question, customer=customer):
                    scoped = question.replace('今年', '今年 ' + customer)
                    self.assertEqual(report_customer_scope(scoped), customer.casefold())
                    validate_business_action(scoped, dict(payload, customer=customer))
                    with self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(scoped, dict(payload, customer=customer, dimensions=[]))
        for label in ('separately', 'By Product'):
            self.assertEqual(report_customer_scope(f'今年客户名称为 {label} 的销量'), label.casefold())
        for question in ('今年按产品分别的销量', '2025年9月各产品的销量'):
            self.assertEqual(report_customer_scope(question), '')
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action('今年名称为冰袋的产品销量', dict(payload, customer=''))

    def test_chinese_customer_around_an_explicit_period_cannot_be_dropped(self):
        questions = ('华润万家今年销量是多少？', '华润万家2025年9月销量是多少？',
                     '2025年华润万家销量是多少？', '2025年华润万家的销售额是多少？',
                     '今年客户华润万家的销量是多少？')
        for question in questions:
            with self.subTest(question=question):
                self.assertEqual(report_customer_scope(question), '华润万家')
                payload = dict(action='plan_sales_detail', metric='amount' if '销售额' in question else 'quantity', dimensions=[])
                validate_business_action(question, dict(payload, customer='华润万家'))
                for customer in ('', '沃尔玛'):
                    with self.assertRaises(ChangxiangAIQueryError):
                        validate_business_action(question, dict(payload, customer=customer))
        with self.assertRaises(ChangxiangAIQueryError):
            report_customer_scope('华润万家今年销量是多少？沃尔玛去年销量是多少？')
        from tests.test_changxiang_ai_context_guards import previous, validate
        history = previous('华润万家今年销量是多少？')
        validate('改成销售额', '华润万家今年销售额是多少？', history)
        with self.assertRaises(ChangxiangAIQueryError) as error:
            validate('改成销售额', '今年销售额是多少？', history)
        self.assertEqual(error.exception.code, 'context_contract_mismatch')

    def test_quarter_phrases_are_not_customers_but_real_names_remain_bound(self):
        for phrase in ('每个季度', '各个季度', '逐季度', '分季度', '按季', '逐季', '按自然季度'):
            for customer in ('', 'Sainsbury'):
                with self.subTest(phrase=phrase, customer=customer):
                    question = f'今年 {customer} {phrase}统计销量和销售额'
                    self.assertEqual(report_customer_scope(question), customer.casefold())
                    validate_business_action(question, dict(action='plan_sales_detail', customer=customer,
                                                            metrics=['quantity','amount'], dimensions=['quarter']))
        for question in ('去年第二季度比前年第二季度销售额差多少', '今年哪个季度销量最高'):
            self.assertEqual(report_customer_scope(question), '')
        for label, customer in (('自然家居', '自然家居'), ('分季度商贸', '分季度商贸'), ('客户名称为分季度', '分季度')):
            question = f'今年{label}的销量是多少？'
            self.assertEqual(report_customer_scope(question), customer)
            with self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, dict(action='plan_sales_detail', customer='', metric='quantity'))

    def test_multiple_keycodes_sum_and_product_breakdown_use_complete_union(self):
        for separator in ('和', '、', '，'):
            question = f'今年 Sainsbury 的 Keycode K1{separator}K2 合计销量是多少？'
            self.assertFalse(needs_compound_plan(question))
            answer = self.agent_answer(question, self.payload(keycodes=['K1', 'K2'], dimensions=[]))
            self.assertEqual(answer.verification_status, 'verified')
            self.assertEqual({(r['unit'], r['value']) for r in answer.records}, {('PCS', '15'), ('SET', '2')})
        answer = self.agent_answer('今年 Sainsbury 的 Keycode K1 和 K2 分别销量是多少？',
                                  self.payload(keycodes=['K1', 'K2'], dimensions=['product']))
        self.assertEqual({row['keycode'] for row in answer.records}, {'K1', 'K2'})

    def test_missing_extra_or_collapsed_identifier_scope_cannot_pass_planning(self):
        question = '今年 Sainsbury 的 Keycode K1 和 K2 分别出了多少货？'
        for overrides in ({'keycode': 'K1'}, {'keycodes': ['K1', 'K9'], 'dimensions': ['product']},
                          {'keycodes': ['K1', 'K2', 'K9'], 'dimensions': ['product']},
                          {'keycodes': ['K1', 'K2'], 'dimensions': []}):
            with self.subTest(overrides=overrides), self.assertRaises(ChangxiangAIQueryError):
                self.agent_answer(question, self.payload(**overrides))

    def test_union_never_claims_to_answer_exclusion_range_or_same_po_intersection(self):
        for question in ('今年排除 Keycode K1 和 K2 的销量', '今年Keycode K1到K2的销量',
                         '今年 Keycode K1 和 K2 同一 PO 的销量'):
            with self.subTest(question=question), self.assertRaises(ChangxiangAIQueryError):
                validate_business_action(question, self.payload(keycodes=['K1','K2']))

    def test_keycode_array_is_bounded_and_cannot_conflict_with_singular(self):
        for overrides in ({'keycodes': []}, {'keycodes': ['K1', 'k1']}, {'keycodes': ['']},
                          {'keycodes': ['K1'], 'keycode': 'K1'}, {'keycodes': [True]},
                          {'keycodes': ['K' + str(i) for i in range(11)]}):
            with self.subTest(overrides=overrides), self.assertRaises(ChangxiangAIQueryError):
                business_report(self.reader(), self.payload(**overrides), now=NOW)

    def test_two_aliases_of_one_product_count_each_source_line_once(self):
        self.lines('p1')[0]['ItemNo'] = '43751136（72790618*4A）'
        answer = self.agent_answer('今年 Sainsbury Keycode 43751136 和 72790618 合计销量是多少？',
                                  self.payload(keycodes=['43751136', '72790618'], dimensions=[]))
        self.assertEqual([(r['unit'], r['value']) for r in answer.records], [('PCS', '10')])
        self.assertEqual(answer.verification_status, 'verified')

    def test_one_alias_cannot_map_to_multiple_primary_products(self):
        self.lines('p1')[0]['CustomerItemNo'] = 'ALIAS1'
        self.lines('p1')[1]['CustomerItemNo'] = 'ALIAS1'
        with self.assertRaises(ChangxiangAIQueryError) as error:
            business_report(self.reader(), self.payload(keycodes=['ALIAS1', 'K1']), now=NOW)
        self.assertEqual(error.exception.code, 'source_ambiguous')

    def test_requested_product_without_records_is_visible_and_not_zero(self):
        answer = self.agent_answer('今年 Sainsbury Keycode K1 和 K9 分别销量是多少？',
                                  self.payload(keycodes=['K1', 'K9'], dimensions=['product']))
        self.assertEqual(answer.verification_status, 'insufficient')
        self.assertTrue(any('K9' in warning and '不能解释为销量为零' in warning for warning in answer.warnings))
        self.assertEqual({row['keycode'] for row in answer.records}, {'K1'})

    def test_nearest_delivery_inside_explicit_month_does_not_escape_window(self):
        self.add('next', '2026-09-10', [('K4', '3', '1', 'PCS')])
        self.add('oct', '2026-10-12', [('K5', '20', '1', 'PCS')])
        payload = dict(action='next_delivery_products', customer='')
        answer = self.agent_answer('2026年10月最近的交期有多少产品，分别哪些客户？', payload)
        self.assertEqual({r['delivery'] for r in answer.records}, {'2026-10-12'})
        self.assertIn('20 PCS', answer.answer)
        self.assertTrue(any('2026-10-01' in value and '2026-11-01' in value for value in answer.query_filters))
        answer = self.agent_answer('最近的交期有多少产品，分别哪些客户？', payload)
        self.assertEqual({r['delivery'] for r in answer.records}, {'2026-09-10'})

    def test_nearest_question_cannot_execute_whole_month_as_a_detail_report(self):
        question = '2026年10月最近的一个交期有多少产品，分别是哪些客户？'
        payload = dict(customer='', metric='quantity', scope='period', group_by='detail',
                       start_date='2026-10-01', end_date_exclusive='2026-11-01')
        for action in ('plan_sales_detail', 'plan_fulfillment_history'):
            with self.subTest(action=action), self.assertRaises(ChangxiangAIQueryError) as error:
                validate_business_action(question, dict(payload, action=action))
            self.assertEqual(error.exception.code, 'agent_contract_mismatch')
        correct = dict(payload, action='next_delivery_products')
        validate_business_action(question, correct)
        _validated(correct)
        with self.assertRaises(ChangxiangAIQueryError) as wrapped:
            _validated(dict(action='next_delivery_products', parameters=payload))
        self.assertIn('parameters', str(wrapped.exception))

    def test_nearest_fixed_action_rejects_aggregation_and_keeps_all_requested_identities(self):
        question = '2026年10月最近的一个交期有多少产品，分别是哪些客户？'
        payload = dict(action='next_delivery_products', customer='', metric='quantity', scope='period',
                       start_date='2026-10-01', end_date_exclusive='2026-11-01')
        for group in ('product', 'customer', 'po', 'month', 'quarter'):
            for validate in (lambda p: validate_business_action(question, p), _validated):
                with self.subTest(group=group, validate=validate), self.assertRaises(ChangxiangAIQueryError):
                    validate(dict(payload, group_by=group))
        self.add('early1', '2026-10-03', [('K1', '3', '1', 'PCS')])
        self.add('early2', '2026-10-03', [('K1', '4', '1', 'PCS')])
        self.headers[-1].update(CustomerNo='C2', CustomerShortName='TARGET')
        self.sales[-1]['CustomerNo'] = 'C2'
        self.add('later', '2026-10-12', [('K2', '99', '1', 'PCS')])
        for detail in ({}, {'group_by':'detail'}):
            correct = dict(payload, **detail)
            validate_business_action(question, correct)
            _validated(correct)
            answer = business_report(self.reader(), correct, now=NOW)
            self.assertEqual(len(answer.records), 2)
            self.assertEqual({r['customer'] for r in answer.records}, {'Sainsbury','TARGET'})
            self.assertEqual({r['delivery'] for r in answer.records}, {'2026-10-03'})
            self.assertEqual({r['keycode'] for r in answer.records}, {'K1'})
            self.assertEqual(len({r['po'] for r in answer.records}), 2)

    def test_delivery_field_list_keeps_one_model_call_and_one_report_execution(self):
        question = '下季度 Sainsbury 最近的交期有哪些产品和客户，列出 PO 和 Keycode'
        self.assertFalse(needs_compound_plan(question))
        self.add('nearest', '2026-10-03', [('K1', '3', '1', 'PCS')])
        self.add('later', '2026-11-01', [('K2', '99', '1', 'PCS')])
        with patch('portal_tools.changxiang_ai_query.general_agent.business_report', wraps=business_report) as execute:
            answer = self.agent_answer(question, dict(action='next_delivery_products', customer='Sainsbury'))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(execute.call_args.args[1]['action'], 'next_delivery_products')
        self.assertEqual(execute.call_args.args[1]['start_date'], '2026-10-01')
        self.assertEqual(execute.call_args.args[1]['end_date_exclusive'], '2027-01-01')
        self.assertEqual({row['delivery'] for row in answer.records}, {'2026-10-03'})
        self.assertEqual({row['keycode'] for row in answer.records}, {'K1'})
        self.assertEqual(answer.report_sections, ())

    def test_delivery_only_absorbs_attached_detail_on_the_same_scope(self):
        for question in ('最近交期有哪些产品？列出所有 PO 和 Keycode',
                         '下季度 Sainsbury 最近交期有哪些产品，列出 Sainsbury 的 PO 和 Keycode',
                         '最近交期列出 PO 和 Keycode'):
            with self.subTest(question=question):
                self.assertFalse(needs_compound_plan(question))
        for question in ('最近交期；列出今年所有计划明细',
                         '下季度 Sainsbury 最近交期有哪些产品？列出本月 PO 和 Keycode 明细',
                         '下季度 Sainsbury 最近交期有哪些产品？列出 KMART 的 PO 和 Keycode 明细',
                         '下季度 Sainsbury Keycode K1 最近交期有哪些产品？列出 Keycode K2 的明细',
                         '下季度 Sainsbury 最近交期有哪些产品？列出所有客户的明细',
                         '最近交期？列出所有计划明细',
                         '下季度最近交期？列出下季度所有 PO 和 Keycode'):
            with self.subTest(question=question):
                self.assertTrue(needs_compound_plan(question))

    def test_nearest_empty_month_cannot_fall_back_to_later_or_today(self):
        self.add('oct', '2026-10-12', [('K5', '20', '1', 'PCS')])
        answer = self.agent_answer('2026年11月最近的交期有哪些产品？', dict(action='next_delivery_products', customer=''))
        self.assertEqual(answer.verification_status, 'insufficient')
        self.assertEqual(answer.records, ())
        answer = self.agent_answer('2025年5月最近的交期有哪些产品？', dict(action='next_delivery_products', customer=''))
        self.assertEqual({r['delivery'] for r in answer.records}, {'2025-05-01'})

    def test_nearest_date_is_chosen_after_zero_cancelled_and_product_filters(self):
        self.add('octzero', '2026-10-01', [('K1', '0', '1', 'PCS')])
        self.add('octcancel', '2026-10-02', [('K1', '9', '1', 'PCS')], status='已作废')
        self.add('octother', '2026-10-03', [('K9', '9', '1', 'PCS')])
        self.add('octvalid', '2026-10-12', [('K1', '20', '1', 'PCS')])
        answer = self.agent_answer('2026年10月 Sainsbury Keycode K1 最近的交期有哪些产品？',
            dict(action='next_delivery_products', customer='Sainsbury', keycode='K1'))
        self.assertEqual({r['delivery'] for r in answer.records}, {'2026-10-12'})
        self.assertIn('20 PCS', answer.answer)

    def test_comparison_extremes_are_signed_and_bound_to_explicit_limit(self):
        base = dict(action='plan_sales_comparison', customer='', metric='quantity', dimensions=['product'])
        cases = [('增长最多', 'increase', 'desc', 1), ('增长最少', 'increase', 'asc', 1),
                 ('下降最多', 'decrease', 'asc', 1), ('下降最少', 'decrease', 'desc', 1),
                 ('差额最高', 'all', 'desc', 1), ('差额最低', 'all', 'asc', 1),
                 ('下降最少的前三名', 'decrease', 'desc', 3)]
        for wording, change, direction, limit in cases:
            question = f'2026年比2025年销量{wording}的产品'
            good = dict(base, change_filter=change, direction=direction, limit=limit)
            with self.subTest(wording=wording):
                validate_business_action(question, good)
                for bad in (dict(good, direction='asc' if direction == 'desc' else 'desc'), dict(good, limit=limit+1)):
                    with self.assertRaises(ChangxiangAIQueryError): validate_business_action(question, bad)
        self.assertEqual(comparison_order_controls('下降最少'), {'change_filter': 'decrease', 'direction': 'desc', 'limit': 1})

    def test_production_missing_customer_and_change_filter_are_grounded_before_execution(self):
        question = '2026年9月比2026年8月，销量增长最少的前三名客户'
        # The two exact shapes rejected in real provider acceptance: Flash
        # omitted customer; Pro then omitted the increase-only condition.
        flash = dict(action='plan_sales_comparison', metric='quantity', dimensions=['customer'],
                     compare_start_date='2026-08-01', compare_end_date_exclusive='2026-09-01',
                     start_date='2026-09-01', end_date_exclusive='2026-10-01',
                     direction='asc', limit=3, change_filter='increase', scope='period')
        pro = dict(flash, customer='')
        del pro['change_filter']
        self.headers.clear(); self.sales.clear(); self.details.clear()
        self.add('current', '2026-09-01', [('K1','15','1','PCS')])
        self.add('previous', '2026-08-01', [('K1','10','1','PCS')])
        for payload in (flash, pro):
            with self.subTest(payload=payload):
                original = dict(payload)
                fixed = pin_report_dates(payload, question, now=NOW)
                self.assertEqual(fixed, dict(flash, customer=''))
                self.assertEqual(payload, original)
                validate_business_action(question, fixed)
                _validated(fixed)
                answer = self.agent_answer(question, payload)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(answer.verification_status, 'verified')
                self.assertEqual([(r['customer_id'], r['unit'], r['difference']) for r in answer.records],
                                 [('c1', 'PCS', '5')])

    def test_only_absent_original_controls_are_filled_and_conflicts_remain_rejected(self):
        question = '2026年比2025年 Sainsbury 销量下降最少的前三名产品'
        base = dict(action='plan_sales_comparison', metric='quantity', dimensions=['product'])
        fixed = pin_report_dates(base, question, now=NOW)
        self.assertEqual({key: fixed[key] for key in ('customer','change_filter','direction','limit')},
                         dict(customer='sainsbury', change_filter='decrease', direction='desc', limit=3))
        validate_business_action(question, fixed)
        _validated(fixed)
        for field, value in (('customer', ''), ('customer', 'TARGET'), ('customer', None),
                             ('change_filter', 'all'), ('change_filter', 'increase'),
                             ('direction', 'asc'), ('direction', ''), ('limit', 4), ('limit', None)):
            with self.subTest(field=field, value=value):
                wrong = pin_report_dates(dict(base, **{field:value}), question, now=NOW)
                self.assertEqual(wrong[field], value)
                with self.assertRaises(ChangxiangAIQueryError):
                    validate_business_action(question, wrong)

    def test_control_defaults_respect_action_and_never_invent_grouping_or_limits(self):
        ranking = pin_report_dates(dict(action='plan_product_ranking', metric='quantity'),
                                   '今年销量最低的产品', now=NOW)
        self.assertEqual((ranking['direction'], ranking['limit'], ranking['customer']), ('asc',1,''))
        self.assertNotIn('change_filter', ranking)
        _validated(ranking)
        for question, dimensions in (('2026年比2025年销量增长了多少', []),
                                     ('2026年比2025年按客户比较销量差额', ['customer'])):
            with self.subTest(question=question):
                fixed = pin_report_dates(dict(action='plan_sales_comparison', metric='quantity', dimensions=dimensions),
                                         question, now=NOW)
                self.assertFalse(set(fixed) & {'limit','direction','change_filter'})
                validate_business_action(question, fixed)
                _validated(fixed)
        question = '2026年比2025年销量增长最少的前三名客户'
        missing_group = pin_report_dates(dict(action='plan_sales_comparison', metric='quantity'), question, now=NOW)
        self.assertNotIn('dimensions', missing_group)
        self.assertNotIn('group_by', missing_group)
        with self.assertRaises(ChangxiangAIQueryError):
            validate_business_action(question, missing_group)
        ordinary = pin_report_dates(dict(action='plan_sales_detail', metric='quantity'), '今年销量是多少', now=NOW)
        self.assertFalse(set(ordinary) & {'limit','direction','change_filter'})

    def test_completion_does_not_infer_identifiers_metrics_or_accept_unknown_shapes(self):
        for question in ('今年 Sainsbury Keycode K1 的销量是多少', '今年 Sainsbury PO P1 的销量是多少',
                         '今年 Sainsbury 销售额是多少'):
            with self.subTest(question=question):
                fixed = pin_report_dates(dict(action='plan_sales_detail'), question, now=NOW)
                self.assertFalse(set(fixed) & {'keycode','keycodes','po','metric','metrics','dimensions','group_by'})
                with self.assertRaises(ChangxiangAIQueryError):
                    validate_business_action(question, fixed)
        with self.assertRaises(ChangxiangAIQueryError) as ambiguity:
            pin_report_dates(dict(action='plan_sales_detail'), '今年 Sainsbury 和 KMART 的销量是多少', now=NOW)
        self.assertEqual(ambiguity.exception.code, 'query_clarification_needed')
        for payload in ({}, {'action':'plan_unknown'}, {'action':'plan_sales_detail','parameters':{'metric':'quantity'}},
                        {'action':'next_delivery_products','period':{'start_date':'2026-01-01'}},
                        {'action':'plan_sales_detail','sql':'SELECT 1'}):
            with self.subTest(payload=payload):
                fixed = pin_report_dates(payload, '今年销量是多少', now=NOW)
                for key, value in payload.items(): self.assertEqual(fixed[key], value)
                if payload.get('action') in {None, 'plan_unknown'}: self.assertNotIn('customer', fixed)
                with self.assertRaises(ChangxiangAIQueryError): _validated(fixed)

    def test_compound_missing_controls_use_own_fragment_and_inherited_customer(self):
        question = '今年 Sainsbury 销量合计多少？2026年比2025年销量下降最少的前三名产品。'
        plan = {'action':'report_bundle', 'items':[
            dict(id='part_1', title='汇总', source_ids=['source_1'], question='模型写成其他客户',
                 payload=dict(action='plan_sales_detail', metric='quantity', dimensions=[])),
            dict(id='part_2', title='比较', source_ids=['source_2'], question='模型写成增长最多',
                 payload=dict(action='plan_sales_comparison', metric='quantity', dimensions=['product']))]}
        items = validate_compound_plan(question, plan, now=NOW)
        self.assertEqual(items[0]['payload']['customer'], 'sainsbury')
        self.assertFalse(set(items[0]['payload']) & {'direction','limit','change_filter'})
        self.assertEqual({key:items[1]['payload'][key] for key in ('customer','direction','limit','change_filter')},
                         dict(customer='sainsbury', direction='desc', limit=3, change_filter='decrease'))
        plan['items'][1]['payload']['change_filter'] = 'increase'
        with self.assertRaises(ChangxiangAIQueryError): validate_compound_plan(question, plan, now=NOW)

    def test_comparison_least_returns_smallest_magnitude_and_preserves_ties(self):
        self.headers.clear(); self.sales.clear(); self.details.clear()
        for code, current, previous in [('K1','10','30'), ('K2','15','20'), ('K3','10','15'),
                                        ('K4','20','10'), ('K5','12','10')]:
            self.add(code+'now', '2026-05-01', [(code, current, '1', 'PCS')])
            self.add(code+'old', '2025-05-01', [(code, previous, '1', 'PCS')])
        for phrase, change, direction, winners in [('下降最少', 'decrease', 'desc', {'K2','K3'}),
                                                    ('增长最少', 'increase', 'asc', {'K5'})]:
            payload = dict(action='plan_sales_comparison', customer='', metric='quantity', dimensions=['product'],
                           change_filter=change, direction=direction, limit=1)
            answer = self.agent_answer('2026年比2025年销量'+phrase+'的产品', payload)
            self.assertEqual({row['keycode'] for row in answer.records}, winners)

    def test_compound_inherits_entire_keycode_collection(self):
        question = '今年 Sainsbury Keycode K1 和 K2 的销量合计是多少？分别按产品汇总销量。'
        plan = {'action': 'report_bundle', 'items': [
            dict(id='part_1', title='合计', source_ids=['source_1'], question='今年销量',
                 payload=self.payload(keycodes=['K1','K2'], dimensions=[])),
            dict(id='part_2', title='分别', source_ids=['source_2'], question='今年销量',
                 payload=self.payload(keycodes=['K1','K2'], dimensions=['product'])),
        ]}
        items = validate_compound_plan(question, plan, now=NOW)
        self.assertTrue(all(item['payload']['keycodes'] == ['K1', 'K2'] for item in items))
        self.assertTrue(all('K1、K2' in item['question'] for item in items))
        plan['items'][1]['payload']['keycodes'] = ['K1']
        with self.assertRaises(ChangxiangAIQueryError): validate_compound_plan(question, plan, now=NOW)

    def test_two_different_collections_are_not_collapsed_into_one_union(self):
        question = '今年 Sainsbury Keycode K1 和 K2 合计销量是多少？Keycode K1 和 K3 合计销量是多少？'
        self.assertTrue(needs_compound_plan(question))
        plan = {'action': 'report_bundle', 'items': [
            dict(id='part_1', title='第一组', source_ids=['source_1'], question='今年销量',
                 payload=self.payload(keycodes=['K1','K2'], dimensions=[])),
            dict(id='part_2', title='第二组', source_ids=['source_2'], question='今年销量',
                 payload=self.payload(keycodes=['K1','K3'], dimensions=[])),
        ]}
        items = validate_compound_plan(question, plan, now=NOW)
        self.assertEqual(items[1]['payload']['keycodes'], ['K1','K3'])

    def test_explicit_all_customers_in_later_section_overrides_global_customer(self):
        question = '今年 Sainsbury 销量合计多少？今年全部客户销售额合计多少？'
        plan = {'action': 'report_bundle', 'items': [
            dict(id='part_1', title='客户', source_ids=['source_1'], question='今年销量',
                 payload=self.payload(dimensions=[])),
            dict(id='part_2', title='全部', source_ids=['source_2'], question='今年销售额',
                 payload={**self.payload(dimensions=[]), 'customer':'', 'metric':'amount'}),
        ]}
        items = validate_compound_plan(question, plan, now=NOW)
        self.assertEqual(items[0]['payload']['customer'], 'Sainsbury')
        self.assertEqual(items[1]['payload']['customer'], '')

    def test_compound_nearest_month_and_least_comparison_keep_canonical_scope(self):
        question = '2026年10月 Sainsbury 最近的交期有哪些产品？2026年比2025年 Sainsbury 销量下降最少的产品。'
        plan = {'action': 'report_bundle', 'items': [
            dict(id='part_1', title='交期', source_ids=['source_1'], question='最近交期',
                 payload=dict(action='next_delivery_products', customer='Sainsbury')),
            dict(id='part_2', title='比较', source_ids=['source_2'], question='比较',
                 payload=dict(action='plan_sales_comparison', customer='Sainsbury', metric='quantity',
                              dimensions=['product'], change_filter='decrease', direction='desc', limit=1)),
        ]}
        items = validate_compound_plan(question, plan, now=NOW)
        self.assertEqual(items[0]['payload']['start_date'], '2026-10-01')
        self.assertIn('2026年10月', items[0]['question'])
        self.assertIn('下降最少', items[1]['question'])
        plan['items'][1]['payload']['direction'] = 'asc'
        with self.assertRaises(ChangxiangAIQueryError): validate_compound_plan(question, plan, now=NOW)

    def test_single_extreme_defaults_to_one_only_when_original_requires_it(self):
        self.add('third', '2026-09-05', [('K9', '7', '1', 'PCS')])
        answer = self.agent_answer('今年 Sainsbury 销量最高的产品',
            dict(action='plan_product_ranking', customer='Sainsbury', metric='quantity'))
        self.assertEqual({row['keycode'] for row in answer.records}, {'K1', 'K2'})
        self.assertTrue(all(row['rank'] == '1' for row in answer.records))

    def time_plan(self, *, action='plan_sales_detail', scope='period'):
        return {'action': 'report_bundle', 'items': [
            dict(id='part_1', title='今年汇总', source_ids=['source_1'], question='今年销量',
                 payload=self.payload(dimensions=[])),
            dict(id='part_2', title='独立期间', source_ids=['source_2'], question='模型错误继承今年',
                 payload=dict(action=action, customer='Sainsbury', metric='quantity', scope=scope,
                              **({'dimensions': []} if action == 'plan_sales_detail' else {}))),
        ]}

    def test_compound_relative_periods_use_the_same_parser_as_single_reports(self):
        periods = (
            '今天', '今日', '昨天', '昨日', '前天', '明天', '后天',
            '本周', '这周', '上周', '下周', '下个星期', '本月', '这个月',
            '上月', '上个月', '下月', '下个月', '本季度', '这个季度', '这季度',
            '当前季度', '上季度', '上个季度', '上一个季度', '下季度', '下个季度', '下一个季度',
            '去年', '年初至今', '今年以来', '本年度至今', '2025年上半年', '2025年下半年',
            '最近3天', '过去2周', '未来3天', '接下来2周', '最近3个月', '未来2个月',
            '近半年', '最近半年', '过去一年', '2026年9到10月',
        )
        for period in periods:
            with self.subTest(period=period):
                local = period + '销量合计多少'
                question = '今年 Sainsbury 销量合计多少？' + local + '？'
                self.assertTrue(needs_compound_plan(question))
                windows = resolved_report_windows(local, now=NOW)
                self.assertEqual(len(windows), 1)
                items = validate_compound_plan(question, self.time_plan(), now=NOW)
                self.assertEqual(items[0]['payload']['start_date'], '2026-01-01')
                self.assertEqual((items[1]['payload']['start_date'], items[1]['payload']['end_date_exclusive']),
                                 tuple(day.isoformat() for day in windows[0]))
                self.assertEqual(resolved_report_windows(items[1]['question'], now=NOW), windows)
                self.assertNotIn('模型', items[1]['question'])

    def test_compound_year_sales_then_future_delivery_keeps_independent_window_and_records(self):
        self.add('tomorrow', '2026-09-10', [('K4', '3', '1', 'PCS')])
        self.add('oct', '2026-10-12', [('K5', '20', '1', 'PCS')])
        for period, expected_date in [('下个月', '2026-10-12'), ('下季度', '2026-10-12'),
                                      ('未来30天', '2026-09-10'), ('本周', '2026-09-10')]:
            with self.subTest(period=period):
                question = f'今年 Sainsbury 销量合计多少？{period}最近的交期有哪些产品？'
                items = validate_compound_plan(question, self.time_plan(action='next_delivery_products'), now=NOW)
                expected = pin_report_dates(dict(action='next_delivery_products', customer='Sainsbury'),
                                            period + '最近的交期有哪些产品？', now=NOW)
                for field in ('scope', 'start_date', 'end_date_exclusive'):
                    self.assertEqual(items[1]['payload'][field], expected[field])
                answer = business_report(self.reader(), items[1]['payload'], now=NOW)
                self.assertEqual({row['delivery'] for row in answer.records}, {expected_date})
                independent = business_report(self.reader(), expected, now=NOW)
                self.assertEqual(answer.records, independent.records)
                self.assertEqual(answer.verification_status, independent.verification_status)

    def test_compound_open_future_and_history_do_not_inherit_first_year(self):
        for word, scope in [('未来', 'future'), ('以后', 'future'), ('后续', 'future'),
                            ('历史累计', 'history'), ('到现在', 'history')]:
            with self.subTest(word=word):
                items = validate_compound_plan('今年 Sainsbury 销量合计多少？' + word + '销量合计多少？',
                                               self.time_plan(scope=scope), now=NOW)
                self.assertEqual(items[1]['payload']['scope'], scope)
                self.assertNotIn('start_date', items[1]['payload'])
                self.assertNotIn('今年', items[1]['question'])
        items = validate_compound_plan('今年 Sainsbury 销量合计多少？未来最近的交期有哪些产品？',
                                       self.time_plan(action='next_delivery_products'), now=NOW)
        self.assertNotIn('start_date', items[1]['payload'])
        self.assertNotIn('今年', items[1]['question'])

    def test_compound_local_yoy_and_mom_own_their_current_period(self):
        for local, expected in [('下个月销量同比差多少', ('2026-10-01','2026-11-01','2025-10-01','2025-11-01')),
                                ('下个月销量环比差多少', ('2026-10-01','2026-11-01','2026-09-01','2026-10-01')),
                                ('本周销量与去年同期比较', ('2026-09-07','2026-09-14','2025-09-07','2025-09-14'))]:
            with self.subTest(local=local):
                items = validate_compound_plan('今年 Sainsbury 销量合计多少？' + local + '？',
                                               self.time_plan(action='plan_sales_comparison'), now=NOW)
                self.assertEqual(tuple(items[1]['payload'][key] for key in (
                    'start_date','end_date_exclusive','compare_start_date','compare_end_date_exclusive')), expected)
                self.assertEqual(pin_report_dates(items[1]['payload'], items[1]['question'], now=NOW), items[1]['payload'])


if __name__ == '__main__': unittest.main()
