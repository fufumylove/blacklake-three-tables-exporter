from __future__ import annotations

import json
import unittest
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from portal_tools.changxiang_ai_query.context import (
    DeepSeekContextResolver,
    _compact_context,
    _approved_numeric_tokens,
    requires_previous_context,
)
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError
from portal_tools.changxiang_ai_query.business_policy import PURCHASE_PLAN_POLICY_VERSION


class _Completions:
    def __init__(self, payloads: list[dict[str, object]]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs, ensure_ascii=False)))
        payload = self.payloads.pop(0)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(
                        content=json.dumps(payload, ensure_ascii=False)
                    )
                )
            ]
        )


def _messages() -> tuple[dict[str, object], ...]:
    return (
        {"role": "user", "content": "给我最近三个月的销售额"},
        {
            "role": "assistant",
            "content": "数据库已按币种汇总。",
            "result": {
                "business_policy_version": PURCHASE_PLAN_POLICY_VERSION,
                "query_filters": [
                    "采购计划：ShippingDate gte 2026-05-11 00:00:00",
                    "采购计划：ShippingDate lt 2026-08-12 00:00:00",
                ],
                "query_plan": ["汇总采购计划，分组：Currency"],
                "record_columns": [],
                "records": [],
                "record_count": 0,
            },
        },
    )


def _resolver(completions: _Completions) -> DeepSeekContextResolver:
    return DeepSeekContextResolver(
        api_key="test-key",
        base_url="https://deepseek.example",
        model="deepseek-v4-flash",
        pro_model="deepseek-v4-pro",
        client_factory=lambda **_kwargs: SimpleNamespace(
            chat=SimpleNamespace(completions=completions)
        ),
    )


def _verified_question(question):
    return [{'role': 'user', 'content': question}, {'role': 'assistant', 'content': '已重新核验。', 'result': {
        'business_policy_version': PURCHASE_PLAN_POLICY_VERSION, 'verification_status': 'verified',
        'resolved_question': question, 'record_columns': [], 'records': [], 'record_count': 0,
    }}]


class DeepSeekContextResolverTests(unittest.TestCase):
    def test_exact_keycode_then_unique_year_corrections_make_no_model_calls(self):
        now = datetime(2026, 9, 30, 12, tzinfo=ZoneInfo('Asia/Shanghai'))
        messages = _verified_question('2025年 Sainsbury Keycode144894138 的销量是多少？')
        completions = _Completions([])
        resolver = _resolver(completions)
        expected = '2025年 Sainsbury Keycode144894154 的销量是多少？'
        for current, standalone in (('改成144894154', expected), ('改成2024年', expected.replace('2025年', '2024年'))):
            result = resolver.resolve(current, messages=messages, now=now)
            self.assertEqual(result.standalone_question, standalone)
            self.assertTrue(result.used_context)
            self.assertIn('无需模型改写', result.model_route)
            self.assertFalse(completions.calls)
            messages += _verified_question(standalone)
        explicit = resolver.resolve('改成 Keycode144894138', messages=messages, now=now)
        self.assertEqual(explicit.standalone_question, '2024年 Sainsbury Keycode144894138 的销量是多少？')
        self.assertFalse(completions.calls)

    def test_exact_partial_keycode_replacement_skips_model_and_keeps_other_id(self):
        source = '2026年9月 Keycode43754205 和 43756353 分别的销量是多少？'
        correct = source.replace('43754205', '43751136')
        completions = _Completions([])
        resolver = _resolver(completions)
        for current in ('把 Keycode43754205 改成43751136，另一款不变',
                        '改成 Keycode43751136，替换原来的Keycode43754205',
                        '把 Keycode43756353 改成43751136，其余编号不变'):
            expected = source.replace('43756353', '43751136') if '把 Keycode43756353' in current else correct
            self.assertEqual(resolver.resolve(current, messages=_verified_question(source)).standalone_question, expected)
            self.assertFalse(completions.calls)

    def test_exact_correction_still_uses_full_contract_and_numeric_validation(self):
        source = '2025年 Sainsbury Keycode144894138 的销量是多少？'
        history = _verified_question(source)
        history[-1]['result']['query_filters'] = ['客户：KMART']
        completions = _Completions([])
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            _resolver(completions).resolve('改成144894154', messages=history)
        self.assertEqual(caught.exception.code, 'context_contract_mismatch')
        self.assertFalse(completions.calls)
        with patch('portal_tools.changxiang_ai_query.context._approved_numeric_tokens', return_value={'2025', '144894138'}):
            with self.assertRaises(ChangxiangAIQueryError) as caught:
                _resolver(completions).resolve('改成144894154', messages=_verified_question(source))
        self.assertEqual(caught.exception.code, 'context_numeric_leak')
        self.assertFalse(completions.calls)

    def test_correction_keeps_model_path_for_incomplete_failed_or_nonannual_history(self):
        source = '2025年 Sainsbury Keycode144894138 的销量是多少？'
        base = _verified_question(source)
        histories = []
        for changes in ({'verification_status': 'partial'}, {'verification_status': 'insufficient'},
                        {'business_policy_version': 'old'}, {'record_count': 25}, {'error_code': 'query_timeout'}):
            history = deepcopy(base); history[-1]['result'].update(changes); histories.append(history)
        hidden = deepcopy(base); hidden[-1]['context_excluded'] = True; histories.append(hidden)
        for history in histories:
            completions = _Completions([{'standalone_question': source.replace('144894138', '144894154'),
                'used_context': True, 'reason': 'fixture', 'confidence': .99}])
            with self.subTest(changes=history[-1]):
                _resolver(completions).resolve('改成144894154', messages=history)
                self.assertEqual(len(completions.calls), 1)
        for source in ('2025年9月 Sainsbury 的销量是多少？', '去年 Sainsbury 的销量是多少？'):
            completions = _Completions([{'standalone_question': '2024年 Sainsbury 的销量是多少？',
                'used_context': True, 'reason': 'fixture', 'confidence': .99}])
            _resolver(completions).resolve('改成2024年', messages=_verified_question(source))
            self.assertEqual(len(completions.calls), 1)

    def test_exact_correction_requires_unique_section_and_preserves_its_scope(self):
        from tests.test_changxiang_ai_compound_presentation import history, presented
        messages = history()
        sections = messages[-1]['result']['report_sections']
        sections[0]['question'] = '2025年 Sainsbury Keycode144894138 的销量是多少？'
        sections[1]['question'] = '2024年 Sainsbury Keycode43754205 的销售额是多少？'
        messages = presented(messages)
        completions = _Completions([])
        result = _resolver(completions).resolve('第二项改成 Keycode43751136', messages=messages)
        self.assertEqual(result.standalone_question, '2024年 Sainsbury Keycode43751136 的销售额是多少？')
        self.assertFalse(completions.calls)
        for current in ('改成43751136', '第三项改成 Keycode43751136', '第一项和第二项改成 Keycode43751136'):
            with self.subTest(current=current), self.assertRaises(ChangxiangAIQueryError) as caught:
                _resolver(completions).resolve(current, messages=messages)
            self.assertEqual(caught.exception.code, 'context_ambiguous')
            self.assertFalse(completions.calls)

    def test_correction_shortcut_never_guesses_multiple_targets_or_missing_old_code(self):
        cases = (
            ('2025年 Keycode144894138 和 144894154 分别的销量是多少？', '改成43751136',
             '2025年 Keycode43751136 的销量是多少？'),
            ('2025年比2024年 Sainsbury 的销量差多少？', '改成2024年',
             '2024年 Sainsbury 的销量是多少？'),
        )
        for source, current, wrong in cases:
            completions = _Completions([{'standalone_question': wrong, 'used_context': True,
                'reason': 'fixture', 'confidence': .99}])
            with self.subTest(current=current), self.assertRaises(ChangxiangAIQueryError) as caught:
                _resolver(completions).resolve(current, messages=_verified_question(source))
            self.assertEqual(caught.exception.code, 'context_ambiguous')
            self.assertEqual(len(completions.calls), 1)
        source = '2025年 Keycode144894138 和 144894154 分别的销量是多少？'
        completions = _Completions([])
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            _resolver(completions).resolve('把 Keycode99999999 改成43751136，其余编号不变',
                                          messages=_verified_question(source))
        self.assertEqual(caught.exception.code, 'context_ambiguous')
        self.assertFalse(completions.calls)

    def test_complete_customer_month_question_does_not_inherit_previous_delivery_products(self) -> None:
        previous = (
            {'role':'user','content':'最近的一个交期有多少产品，分别是哪些客户？把产品和 PO 都列出来。'},
            {'role':'assistant','content':'最近交期有2个产品、2个客户。','result':{
                'business_policy_version':PURCHASE_PLAN_POLICY_VERSION,
                'query_filters':['最近交期：2026-09-15'],
                'records':[{'keycode':'OLD1'},{'keycode':'OLD2'}],
                'record_count':2,
            }},
        )
        for customer in ('Sainsbury', 'TARGET', '客户 A'):
            question = f'最近一个月 {customer} 的销售量是多少，分别有多少产品，把 PO 号和产品 Keycode 都给我列出来。'
            completions = _Completions([])
            with self.subTest(customer=customer):
                self.assertFalse(requires_previous_context(question))
                rewrite = _resolver(completions).resolve(question, messages=previous)
                self.assertEqual(rewrite.standalone_question, question)
                self.assertFalse(rewrite.used_context)
                self.assertFalse(completions.calls)

    def test_grouping_or_relation_words_inside_complete_questions_are_not_history_references(self) -> None:
        for question in (
            '今年的销量和销售额分别是多少？',
            '这个月销售额是多少？',
            '这个季度销售量是多少？',
            '这个星期有哪些交货日期？',
            '上一个季度的销售额是多少？',
            '最近的一个交期有多少产品，分别是哪些客户？',
            'PO 21964864 对应的采购计划有哪些？',
            'keycode 43751136 的当前库存和对应的仓库分别是什么？',
        ):
            with self.subTest(question=question):
                self.assertFalse(requires_previous_context(question))
                completions = _Completions([])
                rewrite = _resolver(completions).resolve(question, messages=_messages())
                self.assertFalse(rewrite.used_context)
                self.assertEqual(rewrite.standalone_question, question)
                self.assertFalse(completions.calls)

    def test_real_references_corrections_and_short_grouping_followups_still_require_context(self) -> None:
        for question in ('它们最近一个月的销量分别是多少？', '这个产品今年出了多少次货？',
                         '每个月分别的', '分别是多少？', '对应的呢？', '今年的销量呢？',
                         '说错了，是43751136这个keycode', '更正为 keycode 43751136',
                         '只看最近一个月 Sainsbury 的销量'):
            with self.subTest(question=question):
                self.assertTrue(requires_previous_context(question))

    def test_timeout_then_keycode_correction_rejects_old_identifier_and_repairs(self) -> None:
        messages = (
            {"role": "user", "content": "keycode 为 21964864 的产品到现在一共出了多少次货？"},
            {"role": "assistant", "content": "完整明细读取耗时较长，请缩短期间或限定客户后重试。", "is_error": True,
             "result": {"error_code": "query_timeout"}},
        )
        completions = _Completions([
            {"standalone_question": f"keycode 为 {keycode} 的产品到现在一共出了多少次货？",
             "used_context": True, "reason": "更正产品编号", "confidence": 0.99}
            for keycode in ("21964864", "43751136")
        ])
        rewrite = _resolver(completions).resolve("说错了，是43751136这个keycode", messages=messages)
        self.assertIn("43751136", rewrite.standalone_question)
        self.assertNotIn("21964864", rewrite.standalone_question)
        self.assertEqual(rewrite.model_route, "Pro（deepseek-v4-pro）")
        self.assertEqual([call['model'] for call in completions.calls], ['deepseek-v4-flash', 'deepseek-v4-pro'])
        self.assertIn("本次新编号必须覆盖历史编号", completions.calls[1]['messages'][1]['content'])
        compact = _compact_context(messages)
        self.assertIn("21964864", compact)
        self.assertIn("上一轮查询没有完成", compact)
        self.assertNotIn("旧业务口径", compact)
        self.assertNotIn("请缩短期间", compact)

    def test_explicit_corrected_keycode_or_po_cannot_be_omitted_even_if_old_number_is_known(self) -> None:
        resolver = _resolver(_Completions([]))
        for current, standalone, prior in (
            ("说错了，是43751136这个keycode", "keycode 21964864 出货多少次", "keycode 21964864 出货多少次"),
            ("改成 PO 21964864", "PO 2643184 的出货数量", "PO 2643184 的出货数量"),
            ("说错了，是43751136这个keycode", "这个产品出了多少次货", "keycode 21964864 出货多少次"),
        ):
            with self.subTest(current=current, standalone=standalone), self.assertRaises(ChangxiangAIQueryError) as captured:
                resolver._validated_rewrite(
                    {"standalone_question": standalone, "used_context": True, "reason": "继承对象", "confidence": 0.99},
                    current=current, messages=({'role':'user','content':prior},), model_route='fixture')
            self.assertEqual(captured.exception.code, 'context_contract_mismatch')

    def test_error_result_never_contributes_numeric_evidence_even_with_current_version(self) -> None:
        messages = ({'role':'assistant', 'is_error':True, 'content':'读取999张后超时', 'result':{
            'business_policy_version':PURCHASE_PLAN_POLICY_VERSION, 'error_code':'query_timeout',
            'query_filters':['客户999'], 'record_columns':[{'key':'keycode','label':'Keycode'}],
            'records':[{'keycode':'88888888'}],
        }},)
        approved = _approved_numeric_tokens('说错了，是43751136这个keycode', messages)
        self.assertIn('43751136', approved)
        self.assertNotIn('999', approved)
        self.assertNotIn('88888888', approved)
        compact = _compact_context(messages)
        self.assertNotIn('999', compact)
        self.assertNotIn('88888888', compact)

    def test_business_modifiers_ordinals_and_elliptical_followups_require_context(self) -> None:
        for question in (
            "只看前者的未出产品",
            "换成按业务员分组",
            "排除已取消的",
            "第二个的采购和库存呢？",
            "出货的产品是什么？",
        ):
            with self.subTest(question=question):
                self.assertTrue(requires_previous_context(question))

    def test_chinese_ranking_and_ordinal_numbers_do_not_trigger_numeric_leak(self) -> None:
        completions = _Completions(
            [
                {
                    "standalone_question": "最近三个月客户 Sainsbury 的销售额明细",
                    "used_context": True,
                    "reason": "承接销售额指标并解析中文排名和序数",
                    "confidence": 0.93,
                }
            ]
        )

        messages = _messages()
        messages[-1]["result"].update(
            verification_status="verified", record_count=2,
            record_columns=[{"key": "customer", "label": "客户"}, {"key": "rank", "label": "排名"}],
            records=[{"customer": "KMART", "rank": "1", "unit": "USD"},
                     {"customer": "Sainsbury", "rank": "2", "unit": "USD"}],
        )
        rewrite = _resolver(completions).resolve(
            "前五名里的第二个呢？",
            messages=messages,
        )

        self.assertIn("Sainsbury", rewrite.standalone_question)
        self.assertEqual(rewrite.model_route, "Pro（deepseek-v4-pro）")

    def test_compact_months_are_semantically_approved_and_use_pro(self) -> None:
        for question in ("我要的是567三个月分别的销售额", "567三个月分别的销售额"):
            with self.subTest(question=question):
                self.assertTrue(requires_previous_context(question))
                completions = _Completions(
                    [
                        {
                            "standalone_question": (
                                "按采购计划交货日期分别统计2026年5月、6月、7月每个月的销售额，"
                                "并按币种列出"
                            ),
                            "used_context": True,
                            "reason": "承接销售额指标并把567三个月展开为5月、6月、7月",
                            "confidence": 0.97,
                        }
                    ]
                )

                rewrite = _resolver(completions).resolve(question, messages=_messages())

                self.assertIn("5月、6月、7月", rewrite.standalone_question)
                self.assertEqual(rewrite.model_route, "Pro（deepseek-v4-pro）")
                self.assertTrue(rewrite.semantic_provenance)
                self.assertEqual(completions.calls[0]["model"], "deepseek-v4-pro")

    def test_unverified_number_is_still_rejected_after_pro(self) -> None:
        completions = _Completions(
            [
                {
                    "standalone_question": "按月统计销售额并只看客户999",
                    "used_context": True,
                    "reason": "按月查看",
                    "confidence": 0.96,
                }
            ]
        )

        with self.assertRaises(ChangxiangAIQueryError) as captured:
            _resolver(completions).resolve("每个月分别的", messages=_messages())

        self.assertEqual(captured.exception.code, "context_numeric_leak")

    def test_low_confidence_flash_context_is_replanned_by_pro(self) -> None:
        completions = _Completions(
            [
                {
                    "standalone_question": "上一轮订单中出货的产品是什么",
                    "used_context": True,
                    "reason": "可能承接上一轮",
                    "confidence": 0.7,
                },
                {
                    "standalone_question": "最近三个月销售合同对应的出货产品是什么",
                    "used_context": True,
                    "reason": "由Pro补全上一轮对象和时间范围",
                    "confidence": 0.94,
                },
            ]
        )

        rewrite = _resolver(completions).resolve(
            "出货的产品是什么？", messages=_messages()
        )

        self.assertEqual(rewrite.model_route, "Pro（deepseek-v4-pro）")
        self.assertEqual(
            [call["model"] for call in completions.calls],
            ["deepseek-v4-flash", "deepseek-v4-pro"],
        )
        self.assertIn("置信度不足", completions.calls[1]["messages"][1]["content"])


if __name__ == "__main__":
    unittest.main()
