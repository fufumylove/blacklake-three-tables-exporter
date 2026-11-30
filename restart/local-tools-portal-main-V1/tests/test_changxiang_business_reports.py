from __future__ import annotations
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from portal_tools.changxiang_ai_query.business_reports import business_report, pin_report_dates
from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError, DeepSeekIntentParser
from tests.test_changxiang_ai_query import _FakeReader, _module, _detail

NOW = datetime(2026, 9, 9, 12)

class BusinessReportTests(unittest.TestCase):
    def setUp(self):
        self.modules = [_module(t, generation=t+'-v1', activated_at=NOW.timestamp()) for t in ('PurchasePlans', 'SalesOrders')]
        self.headers = []; self.sales = []; self.details = {}
        self.add('p1','2026-09-01',[('K1','10','5','PCS'),('K2','2','10','SET')])
        self.add('p2','2026-09-02',[('K1','5','5','PCS')])
        self.add('cancel','2026-09-03',[('K3','999','10','PCS')], status='已作废')
        self.add('2025','2025-05-01',[('K1','10','10','PCS')])
        self.add('2024','2024-05-01',[('K1','10','8','PCS')])
    def add(self, rid, day, lines, status='', currency='USD'):
        h = {'rid':rid,'ShippingDate':day,'CustomerShortName':'Sainsbury','CustomerNo':'C1', 'SalesOrderNo':'SO'+rid,'PurchasePlanNo':rid,'CustomerContractNo':'PO'+rid}
        self.headers.append(h)
        sh = {'rid':'SO'+rid,'SalesOrderNo':'SO'+rid,'SalesOrderStatus':status,'Currency':currency,'CustomerNo':'C1'}
        self.sales.append(sh)
        pl = [{'rid':f'{rid}-{i}', 'ItemNo':k,'OrderQty':q,'Unit':u,'SOL_RecordID':f'SOL-{rid}-{i}', 'DeliveryDate':day, 'PurchasePrice':'9999'} for i,(k,q,p,u) in enumerate(lines)]
        sl = [{'rid':f'SOL-{rid}-{i}', 'ItemNo':k,'SalesPrice':p,'Unit':u,'OrderQty':'999999','ShippingQty':'0'} for i,(k,q,p,u) in enumerate(lines)]
        self.details[('PurchasePlans',rid)] = _detail('PurchasePlans','PurchasePlansLine',rid,pl)
        self.details[('SalesOrders','SO'+rid)] = _detail('SalesOrders','SalesOrdersline','SO'+rid,sl)
    def reader(self):return _FakeReader(self.modules, {'PurchasePlans':self.headers,'SalesOrders':self.sales},self.details)
    def lines(self, rid):return self.details[('PurchasePlans',rid)]['detail_payload']['dataset']['data']['PurchasePlansLine']['data']
    def sales_lines(self, rid):return self.details[('SalesOrders','SO'+rid)]['detail_payload']['dataset']['data']['SalesOrdersline']['data']
    def run_report(self, action='plan_sales_detail', **args):
        return business_report(self.reader(), {'action':action,'customer':'Sainsbury','start_date':'2026-08-11','end_date_exclusive':'2026-09-10',**args},now=NOW)
    def test_complete_plan_po_keycode_quantity_not_order_or_shipping(self):
        result=self.run_report()
        self.assertEqual(result.record_count,3)
        self.assertEqual({r['po'] for r in result.records},{'POp1','POp2'})
        self.assertIn('15 PCS',result.answer);self.assertIn('2 SET',result.answer)
        self.assertEqual(result.facts[0]['value'],'2')
    def test_ranking_separate_units_and_ties(self):
        self.add('tie','2026-09-04',[('K4','15','1','PCS')])
        result=self.run_report('plan_product_ranking',metric='quantity',limit=1)
        self.assertEqual(len(result.records),3)
        self.assertEqual({r['keycode'] for r in result.records},{'K1','K2','K4'})
        self.assertTrue(all(r['rank']=='1' for r in result.records))
    def test_amount_uses_linked_sales_price_not_purchase_cost(self):
        result=self.run_report('plan_product_ranking',metric='amount',limit=1)
        self.assertEqual(result.records[0]['keycode'],'K1');self.assertEqual(result.records[0]['value'],'75')
        self.assertEqual(set(result.records[0]), {'rank','keycode','product','value','unit'})
    def test_comparison_decimal_difference_and_percentage(self):
        result=self.run_report('plan_sales_comparison', start_date='2025-01-01',end_date_exclusive='2026-01-01',compare_start_date='2024-01-01',compare_end_date_exclusive='2025-01-01')
        self.assertEqual(result.records[0]['difference'],'20');self.assertEqual(result.records[0]['rate'],'25.00%')
    def test_currencies_never_combined(self):
        self.add('cny','2026-09-04',[('K5','100','2','PCS')],currency='CNY')
        result=self.run_report('plan_product_ranking',metric='amount',limit=1)
        self.assertEqual({r['unit'] for r in result.records},{'CNY','USD'})
    def test_missing_period_not_zero(self):
        result=self.run_report('plan_sales_comparison',compare_start_date='2023-01-01',compare_end_date_exclusive='2024-01-01')
        self.assertEqual(result.records[0]['difference'],'无法确定')
    def test_missing_date_not_replaced_with_purchase_due(self):
        self.headers[0]['ShippingDate']='';self.headers[0]['PurchShippingDate']='2026-09-01'
        with self.assertRaises(ChangxiangAIQueryError):self.run_report()
    def test_missing_detail_stops_full_aggregation(self):
        del self.details[('PurchasePlans','p1')]
        with self.assertRaises(ChangxiangAIQueryError):self.run_report()
    def test_unknown_or_mismatching_link_does_not_fabricate_price(self):
        self.lines('p1')[0]['SOL_RecordID']='wrong'
        result=self.run_report('plan_product_ranking',metric='amount',limit=1)
        self.assertIn('无法确认完整销售金额',result.answer);self.assertFalse(result.records)
    def test_blank_link_only_unique_product_unit_fallback(self):
        self.lines('p1')[0]['SOL_RecordID']=''
        self.assertEqual(self.run_report('plan_product_ranking',metric='amount',limit=1).records[0]['value'],'75')
        self.sales_lines('p1').append(dict(self.sales_lines('p1')[0],rid='duplicate'))
        self.assertFalse(self.run_report('plan_product_ranking',metric='amount',limit=1).records)
    def test_multi_po_preserved_as_group_not_invented_split(self):
        self.headers[0]['CustomerContractNo']='PO-A/PO-B'
        result=self.run_report()
        self.assertIn('PO-A/PO-B',{r['po'] for r in result.records})
        self.assertTrue(any('多 PO' in w for w in result.warnings))
    def test_exact_customer_not_fuzzy_union(self):
        self.headers[0]['CustomerNo']='C2';self.headers[0]['CustomerShortName']='Sainsbury Other'
        self.assertEqual(self.run_report().record_count,1)
        with self.assertRaises(ChangxiangAIQueryError):self.run_report(customer='Sains')
    def test_date_upper_boundary_exclusive(self):
        self.headers[0]['ShippingDate']='2026-09-10'
        self.assertEqual(self.run_report().record_count,1)
    def test_all_requested_rows_beyond_twenty(self):
        self.add('many','2026-09-04',[(f'K{i}', '1','1','PCS') for i in range(30)])
        self.assertEqual(self.run_report().record_count,33)
    def test_zero_baseline_no_infinite_growth(self):
        self.sales_lines('2024')[0]['SalesPrice']='0'
        result=self.run_report('plan_sales_comparison',start_date='2025-01-01',end_date_exclusive='2026-01-01',compare_start_date='2024-01-01',compare_end_date_exclusive='2025-01-01')
        self.assertIn('无法计算',result.records[0]['rate'])
    def test_sql_extra_or_negative_qty_rejected(self):
        with self.assertRaises(ChangxiangAIQueryError):self.run_report(sql='SELECT *')
        self.lines('p1')[0]['OrderQty']='-1'
        with self.assertRaises(ChangxiangAIQueryError):self.run_report()
    def test_next_delivery_complete_distinct_products_customers(self):
        self.add('future1','2026-09-10',[('K1','3','1','PCS')])
        self.add('future2','2026-09-10',[('K1','5','1','PCS')])
        self.headers[-1]['CustomerShortName']='TARGET';self.headers[-1]['CustomerNo']='C2'
        self.sales[-1]['CustomerNo']='C2'
        result=business_report(self.reader(),{'action':'next_delivery_products','customer':''},now=NOW)
        self.assertEqual(result.facts[0]['value'],'1');self.assertEqual(result.facts[1]['value'],'2');self.assertEqual(result.record_count,2)
    def test_user_examples_choose_report_path_without_api(self):
        parser=DeepSeekIntentParser(api_key='',base_url='',model='fake')
        for q in ['最近的一个月Sainsbury的销售量是多少，分别有多少产品，把PO号和产品keycode都给我列出来','今年销售量最大的产品是什么','今年产值最高的产品是什么','2025年的销售额和2024年差了多少','最近的一个交期有多少产品，分别是哪些客户']:
            self.assertEqual(parser.parse(q).intent,'general_database_agent')
    def test_single_model_action_returns_server_report_without_rewrite(self):
        calls=[]
        payload={'action':'plan_sales_detail','customer':'Sainsbury','start_date':'2026-08-11','end_date_exclusive':'2026-09-10'}
        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        agent=DeepSeekGeneralQueryAgent('/unused',api_key='fake',base_url='',model='deepseek-v4-pro',reader_factory=lambda _:self.reader(),client_factory=lambda **_:client)
        result=agent.answer('最近一个月Sainsbury销量及所有PO和Keycode',now=NOW)
        self.assertEqual(result.record_count,3);self.assertEqual(len(calls),1)
        self.assertLess(len(str(calls[0]['messages'])),3000)

    def test_relative_month_and_year_boundaries_do_not_depend_on_model_arithmetic(self):
        payload={'action':'plan_sales_detail','customer':'Sainsbury','start_date':'2026-08-10','end_date_exclusive':'2026-09-09'}
        fixed=pin_report_dates(payload,'最近的一个月Sainsbury销售量',now=NOW)
        self.assertEqual((fixed['start_date'],fixed['end_date_exclusive']),('2026-08-11','2026-09-10'))
        fixed=pin_report_dates(payload,'今年的销量',now=NOW)
        self.assertEqual((fixed['start_date'],fixed['end_date_exclusive']),('2026-01-01','2026-09-10'))

    def test_flash_unnecessary_clarification_is_rechecked_by_pro(self):
        outputs=[{'action':'clarify','question':'要列PO吗？'}, {'action':'plan_sales_detail','customer':'Sainsbury','start_date':'2026-08-11','end_date_exclusive':'2026-09-10'}]
        calls=[]
        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(outputs.pop(0))))])
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        agent=DeepSeekGeneralQueryAgent('/unused',api_key='fake',base_url='',model='deepseek-v4-pro',reader_factory=lambda _:self.reader(),client_factory=lambda **_:client)
        result=agent.answer('最近一个月Sainsbury销量及所有PO和Keycode',now=NOW)
        self.assertEqual(result.record_count,3);self.assertEqual(len(calls),2)
        self.assertEqual(calls[0]['temperature'],0)
        self.assertNotIn('temperature',calls[1])

    def test_cache_reuses_only_same_generation_and_same_day(self):
        import tempfile
        from pathlib import Path
        from contextlib import contextmanager
        from dataclasses import replace
        test=self
        class Reader:
            def __init__(self,path):self.state_dir=path;self.calls=0
            def catalog(self):return tuple(test.modules)
            @contextmanager
            def detail_snapshot(self):
                self.calls+=1;yield test.reader()
        with tempfile.TemporaryDirectory() as temp:
            reader=Reader(Path(temp))
            p={'action':'plan_sales_detail','customer':'Sainsbury','start_date':'2026-08-11','end_date_exclusive':'2026-09-10'}
            business_report(reader,p,now=NOW);business_report(reader,p,now=NOW)
            self.assertEqual(reader.calls,1)
            self.modules[0]=replace(self.modules[0],generation_id='new-publication')
            business_report(reader,p,now=NOW)
            self.assertEqual(reader.calls,2)
            business_report(reader,p,now=NOW.replace(day=10))
            self.assertEqual(reader.calls,3)

    def test_verified_line_cache_is_shared_between_filters_but_not_permissions_or_generations(self):
        import tempfile
        from pathlib import Path
        from dataclasses import replace
        from unittest.mock import patch
        from portal_tools.changxiang_ai_query import business_reports as reports
        with tempfile.TemporaryDirectory() as temp:
            reader = self.reader()
            reader.state_dir = Path(temp)
            reader.policy_fingerprint = 'admin'
            payload = {'action':'plan_sales_detail','customer':'Sainsbury',
                       'start_date':'2026-08-11','end_date_exclusive':'2026-09-10','keycode':'K1'}
            with patch.object(reports, '_detail_rows', wraps=reports._detail_rows) as fetch:
                first = business_report(reader,payload,now=NOW)
                count = fetch.call_count
                second = business_report(reader,dict(payload,keycode='K2'),now=NOW)
                self.assertEqual(fetch.call_count,count)
                self.assertIn('15 PCS',first.answer);self.assertIn('2 SET',second.answer)
                reader.policy_fingerprint = 'standard'
                business_report(reader,payload,now=NOW)
                self.assertGreater(fetch.call_count,count)
                count = fetch.call_count
                self.modules[0] = replace(self.modules[0], generation_id='new')
                reader.modules = tuple(self.modules)
                business_report(reader,payload,now=NOW)
                self.assertGreater(fetch.call_count,count)
