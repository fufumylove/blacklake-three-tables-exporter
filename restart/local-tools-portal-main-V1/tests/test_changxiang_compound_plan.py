from copy import deepcopy
from datetime import datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from portal_tools.changxiang_ai_query.compound_plan import needs_compound_plan, request_manifest, validate_compound_plan
from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError, QueryAnswer
from portal_tools.changxiang_ai_query.business_policy import validate_business_action

NOW = datetime(2026, 9, 29, 12, tzinfo=ZoneInfo('Asia/Shanghai'))
QUESTION = '最近一个月 Sainsbury 出了多少货？销量前三的产品是什么？列出 PO 和 Keycode，再和去年同期比较。'


def plan():
    questions = ['最近一个月 Sainsbury 的销量是多少？', '最近一个月 Sainsbury 销量前三的产品是什么？',
                 '最近一个月 Sainsbury 的销量明细，列出 PO 和 Keycode。', '最近一个月 Sainsbury 的销量和去年同期比较差多少？']
    payloads = [dict(action='plan_sales_detail', metrics=['quantity'], dimensions=[]),
                dict(action='plan_business_ranking', metrics=['quantity'], dimensions=['product'], rank_metric='quantity', limit=3),
                dict(action='plan_sales_detail', metric='quantity', group_by='detail'),
                dict(action='plan_sales_comparison', metric='quantity')]
    return {'action': 'report_bundle', 'items': [dict(id=f'part_{i+1}', title='模型猜测 999 万', source_ids=[f'source_{i+1}'], question=q,
              payload={**p, 'customer': 'Sainsbury', 'scope': 'period', 'start_date': '2026-01-01', 'end_date_exclusive': '2026-09-30'})
              for i, (q, p) in enumerate(zip(questions, payloads))]}


class CompoundPlanTests(unittest.TestCase):
    def test_four_requests_have_complete_source_coverage_and_server_titles(self):
        manifest = request_manifest(QUESTION, now=NOW)
        self.assertEqual([s['demands'][0][0] for s in manifest], ['summary', 'ranking', 'detail', 'comparison'])
        items = validate_compound_plan(QUESTION, plan(), now=NOW)
        self.assertEqual(len(items), 4)
        self.assertTrue(all(set(item) == {'id','title','question','payload'} for item in items))
        self.assertTrue(all('999' not in item['title'] for item in items))
        self.assertEqual(items[1]['title'],'产品销量排名')
        self.assertEqual(items[-1]['payload']['compare_start_date'], '2025-08-31')
        self.assertEqual(items[-1]['payload']['compare_end_date_exclusive'], '2025-09-30')
        self.assertEqual({x['payload']['start_date'] for x in items}, {'2026-08-31'})

    def test_simple_multi_metric_and_detail_keep_single_report_fast_path(self):
        for q in ('今年按季度统计销量和销售额', '最近一个月 Sainsbury 出了多少货，并列出 PO 和 Keycode',
                  '今年按月份和客户统计销量、销售额和 PO 次数', '今年销售额最高的客户是谁？'):
            with self.subTest(q=q): self.assertFalse(needs_compound_plan(q))
        self.assertTrue(needs_compound_plan(QUESTION))

    def test_comma_and_unpunctuated_requests_are_not_silently_single_actions(self):
        self.assertTrue(needs_compound_plan(QUESTION.replace('？', '，')))
        question = QUESTION.replace('？', ' ').replace('，', ' ').replace('。', '')
        self.assertTrue(needs_compound_plan(question))
        manifest = request_manifest(question, now=NOW)
        self.assertEqual({d[0] for s in manifest for d in s['demands']}, {'summary','ranking','detail','comparison'})
        candidate = plan()
        for item in candidate['items'][:3]: item['source_ids'] = ['source_1']
        candidate['items'][3]['source_ids'] = ['source_2']
        self.assertEqual(len(validate_compound_plan(question,candidate,now=NOW)),4)

    def test_customer_override_and_listing_ranking_do_not_lose_or_invent_tasks(self):
        self.assertTrue(needs_compound_plan('2025年Sainsbury的销量是多少？同年KMART的销售额是多少？'))
        manifest=request_manifest('2025年销量是多少并列出销量前三的产品',now=NOW)
        self.assertEqual({d[0] for s in manifest for d in s['demands']},{'summary','ranking'})
        manifest=request_manifest('2025年客户Sainsbury销量前三的产品以及销售额前二的客户',now=NOW)
        self.assertEqual([s['demands'][0][2] for s in manifest],['product','customer'])

    def test_incomplete_duplicate_unknown_and_oversized_plans_never_pass(self):
        candidates=[]
        missing=plan();missing['items'].pop();candidates.append(missing)
        repeated=plan();repeated['items'][1]=deepcopy(repeated['items'][0]);repeated['items'][1]['id']='part_2';candidates.append(repeated)
        unknown=plan();unknown['items'][0]['source_ids']=['invented'];candidates.append(unknown)
        extra=plan();extra['claimed_complete']=True;candidates.append(extra)
        too_many=plan();too_many['items']*=2;candidates.append(too_many)
        for candidate in candidates:
            with self.subTest(candidate=candidate),self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(QUESTION,candidate,now=NOW)

    def test_global_scope_cannot_drop_customer_date_or_keycode(self):
        for mutate in (lambda p:p['items'][1]['payload'].update(customer=''),
                       lambda p:p['items'][1]['payload'].update(customer='KMART'),
                       lambda p:p['items'][1]['payload'].update(limit=1)):
            candidate=plan();mutate(candidate)
            with self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(QUESTION,candidate,now=NOW)
        question=QUESTION.replace('Sainsbury','Sainsbury keycode 43751136',1)
        with self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(question,plan(),now=NOW)
        candidate=plan()
        for item in candidate['items']:
            item['payload']['keycode']='43751136'
            item['question']=item['question'].replace('Sainsbury','Sainsbury keycode 43751136')
        self.assertEqual(len(validate_compound_plan(question,candidate,now=NOW)),4)

    def test_model_question_dates_are_never_execution_or_history_authority(self):
        candidate=plan()
        for item in candidate['items']:
            item['question']='今年 Sainsbury（2026-08-30 至 2026-09-29）错误日期及模型猜测'
        items=validate_compound_plan(QUESTION,candidate,now=NOW)
        for item in items:
            self.assertEqual(item['payload']['start_date'],'2026-08-31')
            self.assertNotIn('08-30',item['question'])
            self.assertNotIn('今年',item['question'])
            self.assertNotIn('模型猜测',item['question'])

    def test_two_rankings_question_word_is_not_a_customer(self):
        question='2025年销售额最高的客户是谁？销量前五的产品是什么？'
        candidate=plan();candidate['items']=candidate['items'][:2]
        candidate['items'][0]['payload'].update(action='plan_business_ranking',metrics=['amount'],dimensions=['customer'],rank_metric='amount',limit=1,customer='')
        candidate['items'][1]['payload'].update(limit=5,customer='')
        items=validate_compound_plan(question,candidate,now=NOW)
        self.assertEqual([i['title'] for i in items],['客户销售额排名','产品销量排名'])
        self.assertTrue(all(i['payload']['start_date']=='2025-01-01' for i in items))

    def test_quarter_comparison_uses_original_windows_despite_model_iso_annotations(self):
        question='2025年第二季度 Sainsbury 的销量是多少？再和2024年第二季度比较销量。'
        candidate=plan();candidate['items']=[candidate['items'][0],candidate['items'][3]]
        candidate['items'][1].update(id='part_2',source_ids=['source_2'])
        for item in candidate['items']:
            item['question']='2025年第二季度（2025-04-01 到 2025-06-30）Sainsbury 的销量和2024年第二季度（2024-04-01 到 2024-06-30）比较'
        items=validate_compound_plan(question,candidate,now=NOW)
        self.assertEqual(items[0]['payload']['start_date'],'2025-04-01')
        self.assertEqual(items[1]['payload']['end_date_exclusive'],'2025-07-01')
        self.assertEqual(items[1]['payload']['compare_start_date'],'2024-04-01')
        self.assertEqual(items[1]['payload']['compare_end_date_exclusive'],'2024-07-01')
        self.assertNotIn('2025-04-01',items[1]['question'])

    def test_comparison_rank_is_single_action_and_maximum_is_ranking(self):
        for question in ('2025年比2024年销售额下降最多的前五名客户', '2025年和2024年销售额差额贡献前三名产品',
                         '2025年比2024年销量下降最多的前五名客户', '2025年和2024年销量差额贡献前三名产品'):
            self.assertFalse(needs_compound_plan(question))
            self.assertEqual({d[0] for s in request_manifest(question,now=NOW) for d in s['demands']},{'comparison'})
        question='今年销量最大的产品是什么，产值最高的产品是什么'
        self.assertTrue(needs_compound_plan(question))
        self.assertEqual([s['demands'][0][0] for s in request_manifest(question,now=NOW)],['ranking','ranking'])

    def test_unsupported_original_filters_cannot_disappear_in_rewritten_questions(self):
        for condition in ('销售额只统计 USD','只统计已取消采购计划销量汇总','销售额大于1000的产品汇总',
                          '金额1000元以上的产品汇总','只统计英国的销量','按颜色统计销量'):
            question=f'2025年 Sainsbury {condition}？销售额前三的产品是什么？'
            with self.subTest(condition=condition),self.assertRaises(ChangxiangAIQueryError) as error:
                validate_compound_plan(question,plan(),now=NOW)
            self.assertEqual(error.exception.code,'query_clarification_needed')

    def test_original_multi_metric_rank_order_cannot_be_changed(self):
        question='2025年 Sainsbury 销售额汇总？按销量排名取前三名产品且展示销量和销售额？'
        candidate=plan();candidate['items']=candidate['items'][:2]
        candidate['items'][0]['payload']['metrics']=['amount']
        candidate['items'][1]['payload'].update(metrics=['quantity','amount'],rank_metric='amount')
        with self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(question,candidate,now=NOW)
        candidate['items'][1]['payload']['rank_metric']='quantity'
        items=validate_compound_plan(question,candidate,now=NOW)
        self.assertIn('按销量排名',items[1]['question'])

    def test_local_customer_can_override_global_without_changing_other_items(self):
        question=QUESTION.replace('销量前三的产品','KMART 销量前三的产品')
        candidate=plan();candidate['items'][1]['question']=candidate['items'][1]['question'].replace('Sainsbury','KMART')
        candidate['items'][1]['payload']['customer']='KMART'
        items=validate_compound_plan(question,candidate,now=NOW)
        self.assertEqual([item['payload']['customer'] for item in items],['Sainsbury','KMART','Sainsbury','Sainsbury'])

    def test_unrequested_action_and_unsupported_part_cannot_be_claimed_complete(self):
        candidate=plan();candidate['items'][1]['payload'].update(dimensions=['customer'])
        candidate['items'][1]['question']='最近一个月 Sainsbury 销量前三的客户是什么？'
        with self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(QUESTION,candidate,now=NOW)
        with self.assertRaises(ChangxiangAIQueryError) as error:validate_compound_plan(QUESTION+'另外说明下降原因。',plan(),now=NOW)
        self.assertEqual(error.exception.code,'query_clarification_needed')
        with self.assertRaises(ChangxiangAIQueryError) as error:
            validate_compound_plan(QUESTION.replace('出了多少货','按周统计出了多少货'),plan(),now=NOW)
        self.assertEqual(error.exception.code,'query_clarification_needed')

    def test_original_history_scope_and_ranking_direction_cannot_be_rewritten_away(self):
        question='历史累计 Sainsbury 销量是多少？销量最低的产品是什么？'
        candidate=plan();candidate['items']=candidate['items'][:2]
        for item in candidate['items']:
            item['question']=item['question'].replace('最近一个月','未来').replace('前三','最低')
            item['payload'].update(scope='future')
            item['payload'].pop('start_date');item['payload'].pop('end_date_exclusive')
        candidate['items'][1]['payload'].update(limit=1,direction='asc')
        with self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(question,candidate,now=NOW)
        for item in candidate['items']:
            item['question']=item['question'].replace('未来','历史累计')
            item['payload']['scope']='history'
        self.assertEqual(len(validate_compound_plan(question,candidate,now=NOW)),2)
        candidate['items'][1]['question']=candidate['items'][1]['question'].replace('最低','最高')
        candidate['items'][1]['payload']['direction']='desc'
        with self.assertRaises(ChangxiangAIQueryError):validate_compound_plan(question,candidate,now=NOW)

    def test_quantity_comparison_policy_allows_one_entity_dimension_but_not_other_expansion(self):
        payload=dict(action='plan_sales_comparison',customer='',metric='quantity')
        validate_business_action('2025年销量比2024年差多少',payload)
        for dimension, label in (('customer','客户'),('product','产品')):
            validate_business_action(f'2025年销量比2024年按{label}列出差额贡献',{**payload,'dimensions':[dimension]})
        for q,p in [('2025年和2024年的客户 PO 次数差多少',{**payload,'metric':'batch_count'}),
                    ('2025年比2024年按客户和产品列出销量差额贡献',{**payload,'dimensions':['customer','product']}),
                    ('2025年比2024年按客户列出销量和销售额差额贡献',{**payload,'metrics':['quantity','amount'],'dimensions':['customer']})]:
            with self.assertRaises(ChangxiangAIQueryError):validate_business_action(q,p)

    def test_compound_quantity_drivers_preserve_original_metric_entity_and_top_n(self):
        question='2025年销量汇总？2025年比2024年销量增长最多的前三名产品。'
        candidate={'action':'report_bundle','items':[
            {'id':'part_1','title':'汇总','source_ids':['source_1'],'question':'2025年销量汇总',
             'payload':{'action':'plan_sales_detail','customer':'','scope':'period','metric':'quantity','dimensions':[]}},
            {'id':'part_2','title':'差额','source_ids':['source_2'],'question':'2025年比2024年销量增长最多的前三名产品',
             'payload':{'action':'plan_sales_comparison','customer':'','scope':'period','metric':'quantity','dimensions':['product'],
                        'direction':'desc','change_filter':'increase','limit':3}},
        ]}
        items=validate_compound_plan(question,candidate,now=NOW)
        self.assertEqual(len(items),2)
        self.assertEqual(items[1]['payload']['start_date'],'2025-01-01')
        self.assertEqual(items[1]['payload']['end_date_exclusive'],'2026-01-01')
        self.assertEqual(items[1]['payload']['compare_start_date'],'2024-01-01')
        self.assertEqual(items[1]['payload']['compare_end_date_exclusive'],'2025-01-01')
        for override in ({'metric':'amount'},{'dimensions':[]},{'dimensions':['customer']},
                         {'change_filter':'all'},{'direction':'asc'},{'limit':1}):
            changed=deepcopy(candidate)
            changed['items'][1]['payload'].update(override)
            with self.subTest(override=override),self.assertRaises(ChangxiangAIQueryError):
                validate_compound_plan(question,changed,now=NOW)


class CompoundAgentTests(unittest.TestCase):
    def agent(self, outputs):
        self.calls=[];self.closed=[]
        def create(**kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(outputs.pop(0))))])
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=lambda:self.closed.append(True))
        return DeepSeekGeneralQueryAgent('/unused',api_key='fake',base_url='',model='fake',reader_factory=lambda _:object(),client_factory=lambda **_:client)

    def answer(self):
        return QueryAnswer(intent='compound_business_report',answer='PRIVATE_RESULT_896351',facts=(),evidence=(),warnings=(),cutoff_label='test',source_generation='same')

    def test_full_plan_validated_before_one_bundle_execution_and_no_model_sees_data(self):
        agent=self.agent([plan()])
        with patch('portal_tools.changxiang_ai_query.compound_reports.business_report_bundle',return_value=self.answer()) as execute:
            result=agent.answer(QUESTION,now=NOW)
        execute.assert_called_once();self.assertEqual(len(execute.call_args.args[1]),4)
        self.assertEqual(result.intent,'compound_business_report');self.assertEqual(len(self.calls),1);self.assertTrue(self.closed)
        self.assertNotIn('PRIVATE_RESULT_896351',str(self.calls))

    def test_missing_subtask_repairs_once_before_any_execution(self):
        bad=plan();bad['items'].pop()
        agent=self.agent([bad,plan()])
        with patch('portal_tools.changxiang_ai_query.compound_reports.business_report_bundle',return_value=self.answer()) as execute:
            agent.answer(QUESTION,now=NOW)
        self.assertEqual(len(self.calls),2);execute.assert_called_once()

    def test_unsupported_cause_is_clarified_before_model_or_data_calls(self):
        agent=self.agent([])
        with patch('portal_tools.changxiang_ai_query.compound_reports.business_report_bundle') as execute,self.assertRaises(ChangxiangAIQueryError) as error:
            agent.answer(QUESTION+'另外说明下降原因。',now=NOW)
        self.assertEqual(error.exception.code,'query_clarification_needed')
        self.assertEqual(self.calls,[]);execute.assert_not_called()

    def test_two_invalid_plans_or_source_failure_never_retry_execution(self):
        bad=plan();bad['items'].pop()
        agent=self.agent([bad,bad])
        with patch('portal_tools.changxiang_ai_query.compound_reports.business_report_bundle') as execute,self.assertRaises(ChangxiangAIQueryError):
            agent.answer(QUESTION,now=NOW)
        execute.assert_not_called();self.assertEqual(len(self.calls),2)
        agent=self.agent([plan()])
        with patch('portal_tools.changxiang_ai_query.compound_reports.business_report_bundle',side_effect=ChangxiangAIQueryError('来源变更',code='source_changed')) as execute,self.assertRaises(ChangxiangAIQueryError):
            agent.answer(QUESTION,now=NOW)
        execute.assert_called_once();self.assertEqual(len(self.calls),1)


if __name__=='__main__':unittest.main()
