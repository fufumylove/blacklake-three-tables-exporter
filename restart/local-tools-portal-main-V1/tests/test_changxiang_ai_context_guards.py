"""Explicit follow-up edits and clarification recovery fail closed before queries."""
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from flask import Flask

from portal_tools.changxiang_ai_query.access import access_fingerprint
from portal_tools.changxiang_ai_query.business_policy import PURCHASE_PLAN_POLICY_VERSION as VERSION
from portal_tools.changxiang_ai_query.context import (
    ContextRewrite, DeepSeekContextResolver, _approved_numeric_tokens,
    _compact_context, _numeric_tokens, requires_previous_context,
)
from portal_tools.changxiang_ai_query.routes import ChangxiangAIQueryRouteDeps, register_changxiang_ai_query_routes, _history
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError, QueryAnswer, QueryIntent
from portal_tools.changxiang_ai_query.store import ConversationStore, ensure_store, present_messages

NOW = datetime(2026, 9, 29, 12, tzinfo=ZoneInfo("Asia/Shanghai"))


def previous(question="今年 KMART 的销量是多少？", **result):
    return [{"role": "user", "content": question}, {"role": "assistant", "content": "已重新查询。", "result": {
        "business_policy_version": VERSION, "verification_status": "verified",
        "resolved_question": question, "access_policy_fingerprint": access_fingerprint(False),
        "record_columns": [], "records": [], "record_count": 0, **result,
    }}]


def pending(code="query_clarification_needed"):
    return [{"role": "user", "content": "按客户还是产品统计今年的销售额？"},
            {"role": "assistant", "is_error": True, "content": "请指定要查询的客户。", "result": {
                "error_code": code, "business_policy_version": VERSION,
                "clarification_question": "今年的销售额是多少？",
                "access_policy_fingerprint": access_fingerprint(False),
            }}]


def validate(current, standalone, messages=None, *, used=True, now=NOW):
    return DeepSeekContextResolver._validated_rewrite(
        {"standalone_question": standalone, "used_context": used, "reason": "test", "confidence": .99},
        current=current, messages=previous() if messages is None else messages, model_route="test", now=now)


class ContextGuardTests(unittest.TestCase):
    def test_adjacent_identifier_label_keeps_complete_number_without_authorizing_suffix(self):
        self.assertEqual(_numeric_tokens('Keycode144894154'), {'144894154'})
        self.assertEqual(_numeric_tokens('Keycode 144894154'), {'144894154'})
        self.assertEqual(_numeric_tokens('PO2823750'), {'2823750'})
        self.assertNotIn('44894154', _numeric_tokens('Keycode144894154'))

    def test_browser_bare_keycode_correction_preserves_exact_new_identifier(self):
        history = previous('Sainsbury最近一个月，Keycode144894138的销量是多少？',
                           query_filters=['采购计划交货日期 >= 2026-08-31，< 2026-09-30',
                                          '客户：Sainsbury', 'Keycode 精确别名：144894138'])
        for label in ('Keycode', 'Keycode '):
            standalone=f'Sainsbury最近一个月，{label}144894154的销量是多少？'
            self.assertEqual(validate('改成144894154',standalone,history).standalone_question,standalone)
        for identifier in ('144894138', '144894155', '44894154'):
            with self.subTest(identifier=identifier),self.assertRaises(ChangxiangAIQueryError) as error:
                validate('改成144894154',f'Sainsbury最近一个月，Keycode{identifier}的销量是多少？',history)
            self.assertEqual(error.exception.code,'context_contract_mismatch')
        for suffix in ('并只看客户ABC987654', '并限定2033年', '并只看数量987654'):
            with self.subTest(suffix=suffix),self.assertRaises(ChangxiangAIQueryError) as error:
                validate('改成144894154',f'Sainsbury最近一个月，Keycode144894154的销量是多少？{suffix}',history)
            self.assertEqual(error.exception.code,'context_numeric_leak')
        for question in ('Sainsbury最近一个月的销量是多少？',
                         'Sainsbury最近一个月，Keycode144894138和 PO 2823750 的销量是多少？',
                         'Sainsbury最近一个月，Keycode144894138和Keycode144894154的销量分别是多少？',
                         'Sainsbury最近一个月，Keycode 144894138 和 144894154 的销量分别是多少？',
                         'Sainsbury最近一个月，PO 2823750 和 PO 2826749 的销量分别是多少？',
                         'Sainsbury最近一个月，PO 2823750/2826749 的销量分别是多少？'):
            with self.subTest(question=question):
                with self.assertRaises(ChangxiangAIQueryError) as error:
                    validate('改成144894154','Sainsbury最近一个月，Keycode144894154的销量是多少？',previous(question))
                self.assertEqual(error.exception.code,'context_ambiguous')

    def test_bare_time_and_metric_require_context_and_cannot_claim_independence(self):
        for current in ("去年", "2025年", "去年Q2", "销售额", "销量", "出货次数"):
            with self.subTest(current=current):
                self.assertTrue(requires_previous_context(current))
                with self.assertRaises(ChangxiangAIQueryError) as caught:
                    validate(current, current, used=False)
                self.assertEqual(caught.exception.code, "context_ambiguous")
        with self.assertRaises(ChangxiangAIQueryError):
            DeepSeekContextResolver(api_key="", base_url="", model="").resolve("去年", messages=(), now=NOW)

    def test_explicit_new_year_customer_and_metric_cannot_be_ignored(self):
        for current in ("那去年呢", "只看Sainsbury", "改成销售额"):
            with self.subTest(current=current), self.assertRaises(ChangxiangAIQueryError):
                validate(current, "今年 KMART 的销量是多少？")
        for current, correct in (("那去年呢", "2025年 KMART 的销量是多少？"),
                                 ("2025年", "2025年 KMART 的销量是多少？"),
                                 ("只看Sainsbury", "今年 Sainsbury 的销量是多少？"),
                                 ("改成销售额", "今年 KMART 的销售额是多少？")):
            with self.subTest(current=current):
                self.assertEqual(validate(current, correct).standalone_question, correct)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看Sainsbury", "今年 SainsburyExtra 的销量是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", "今年 KMART 的销量和销售额是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("那去年呢", "今年和去年 KMART 的销量是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看去年", "今年和去年 KMART 的销量是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看最近一个月", "最近一个月和今年 KMART 的销量是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看Sainsbury", "今年 Sainsbury 和 KMART 的销量是多少？", previous(query_filters=["客户：KMART"]))
        for combined in ("今年 KMART 和 Sainsbury 的销量是多少？", "今年 Sainsbury 与 KMART 的销量是多少？"):
            with self.subTest(combined=combined), self.assertRaises(ChangxiangAIQueryError):
                validate("只看Sainsbury", combined)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看Sainsbury", "今年 Sainsbury 的销量和销售额是多少？")
        validate("只看Sainsbury", "今年 Sainsbury 和去年相比的销售额差多少？",
                 previous("今年和去年 KMART 的销售额差多少？"))

    def test_quarter_scope_uses_same_calendar_contract_and_shanghai_now(self):
        validate("去年Q2", "2025年Q2 KMART 的销量是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("去年Q2", "2025年全年 KMART 的销量是多少？")
        # UTC is still December; Shanghai has already entered the next year.
        rollover = datetime(2026, 12, 31, 16, 30, tzinfo=ZoneInfo("UTC"))
        validate("去年", "2026年 KMART 的销量是多少？", now=rollover)

    def test_explicit_comparison_period_order_cannot_reverse(self):
        current = "改成2025年比2024年的销售额"
        validate(current, "2025年比2024年 KMART 的销售额差多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate(current, "2024年比2025年 KMART 的销售额差多少？")
        difference = "改成2025年的销售额和2024年差了多少"
        validate(difference, "2025年和2024年 KMART 的销售额差了多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate(difference, "2024年比2025年 KMART 的销售额差多少？")
        validate("改成今年Q2同比销售额", "今年Q2比去年Q2 KMART 的销售额差多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成今年Q2同比销售额", "去年Q2比今年Q2 KMART 的销售额差多少？")

    def test_comparison_modifier_keeps_resolved_metric_group_customer_and_period_order(self):
        source = "2025年比2024年 Sainsbury 按产品比较销量差额"
        history = previous("按产品比较", resolved_question=source, query_filters=["客户：Sainsbury"])
        correct = "2025年比2024年 Sainsbury 按产品比较销量下降最多的有哪些？"
        self.assertEqual(validate("再看下降最多的", correct, history).standalone_question, correct)
        wrong = (
            correct.replace("销量", "销售额"),
            correct.replace("按产品", "按客户"),
            correct.replace("Sainsbury", "KMART"),
            correct.replace("下降最多", "增长最多"),
            correct.replace("2025年比2024年", "2024年比2025年"),
            correct.replace("2025年比2024年", "2025年"),
        )
        for rewrite in wrong:
            with self.subTest(rewrite=rewrite), self.assertRaises(ChangxiangAIQueryError) as caught:
                validate("再看下降最多的", rewrite, history)
            self.assertEqual(caught.exception.code, "context_contract_mismatch")

    def test_comparison_dimension_replacement_preserves_quantity_and_explicit_metric_change_is_allowed(self):
        history = previous("2025年比2024年按产品比较销量差额")
        correct = "2025年比2024年按客户比较销量差额"
        self.assertEqual(validate("改成按客户比较", correct, history).standalone_question, correct)
        for rewrite in (
            "2025年比2024年按产品比较销量差额",
            "2025年比2024年按客户和产品汇总销量差额",
            "2025年比2024年按客户比较销售额差额",
        ):
            with self.subTest(rewrite=rewrite), self.assertRaises(ChangxiangAIQueryError):
                validate("改成按客户比较", rewrite, history)
        amount = "2025年比2024年按产品比较销售额差额"
        self.assertEqual(validate("改成销售额", amount, history).standalone_question, amount)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", "2025年比2024年按客户比较销售额差额", history)

    def test_short_modifier_preserves_natural_entity_dimension_and_identifier(self):
        history = previous("2025年比2024年销量增长最多的产品是什么？")
        validate("再看下降最多的", "2025年比2024年销量下降最多的产品是什么？", history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("再看下降最多的", "2025年比2024年销量下降最多的客户是什么？", history)
        identified = previous("2025年比2024年 Keycode144894138 按客户比较销量差额")
        validate("改成销售额", "2025年比2024年 Keycode144894138 按客户比较销售额差额", identified)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", "2025年比2024年按客户比较销售额差额", identified)

    def test_metric_and_dimension_edits_keep_prior_change_direction_until_explicitly_changed(self):
        history = previous("2025年比2024年 Sainsbury 按产品比较销量下降最多的有哪些？",
                           query_filters=["客户：Sainsbury"])
        for current, correct in (
            ("改成销售额", "2025年比2024年 Sainsbury 按产品比较销售额下降最多的有哪些？"),
            ("改成按客户比较", "2025年比2024年 Sainsbury 按客户比较销量下降最多的有哪些？"),
        ):
            with self.subTest(current=current):
                self.assertEqual(validate(current, correct, history).standalone_question, correct)
                for wrong in (correct.replace("下降", "增长"), correct.replace("下降最多", "差额")):
                    with self.subTest(wrong=wrong), self.assertRaises(ChangxiangAIQueryError) as caught:
                        validate(current, wrong, history)
                    self.assertEqual(caught.exception.code, "context_contract_mismatch")
        increase = "2025年比2024年 Sainsbury 按产品比较销量增长最多的有哪些？"
        self.assertEqual(validate("再看增长最多的", increase, history).standalone_question, increase)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("再看增长最多的", increase.replace("增长", "下降"), history)

    def test_short_modifier_preserves_top_n_and_most_selection_with_explicit_new_n_override(self):
        source = "2025年比2024年按产品比较销量下降最多的前五名"
        history = previous(source)
        correct = source.replace("销量", "销售额")
        validate("改成销售额", correct, history)
        for wrong in (correct.replace("前五名", ""), correct.replace("前五名", "前十名"),
                      correct.replace("下降最多的前五名", "下降的")):
            with self.subTest(wrong=wrong), self.assertRaises(ChangxiangAIQueryError) as caught:
                validate("改成销售额", wrong, history)
            self.assertEqual(caught.exception.code, "context_contract_mismatch")
        validate("改成前三名", source.replace("前五名", "前三名"), history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成前三名", source, history)
        single = previous(source.replace("的前五名", "的产品"))
        validate("改成销售额", correct.replace("前五名", "前一名"), single)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", correct.replace("下降最多的前五名", "下降的产品"), single)

    def test_short_modifier_rejects_explicit_opposite_difference_sort(self):
        source = "2025年比2024年按产品比较销量差额"
        for change, right, wrong in (("下降", "升序", "降序"), ("增长", "降序", "升序")):
            correct = f"2025年比2024年按产品比较销量{change}最多的，按数量差额{right}排列"
            with self.subTest(change=change):
                validate(f"再看{change}最多的", correct, previous(source))
                with self.assertRaises(ChangxiangAIQueryError) as caught:
                    validate(f"再看{change}最多的", correct.replace(right, wrong), previous(source))
                self.assertEqual(caught.exception.code, "context_contract_mismatch")

    def test_preferred_pro_short_modifier_repairs_once_and_keeps_request_timeout(self):
        source = "2025年比2024年 Sainsbury 按产品比较销量下降最多的有哪些？"
        history = previous(source, query_filters=["客户：Sainsbury"])
        correct = source.replace("按产品", "按客户")
        wrong = correct.replace("下降最多", "差额")
        for rewrites, succeeds in (([wrong, correct], True), ([wrong, wrong], False), ([correct], True)):
            calls, factory_args = [], []
            payloads = [{"standalone_question": text, "used_context": True, "reason": "fixture", "confidence": .99}
                        for text in rewrites]
            def factory(**kwargs):
                factory_args.append(kwargs)
                def create(**request):
                    calls.append(request)
                    return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payloads.pop(0))))])
                return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
            resolver = DeepSeekContextResolver(api_key="test", base_url="", model="flash-test", pro_model="pro-test", client_factory=factory)
            with self.subTest(rewrites=rewrites):
                if succeeds:
                    self.assertEqual(resolver.resolve("改成按客户比较", messages=history, now=NOW).standalone_question, correct)
                else:
                    with self.assertRaises(ChangxiangAIQueryError) as caught:
                        resolver.resolve("改成按客户比较", messages=history, now=NOW)
                    self.assertEqual(caught.exception.code, "context_contract_mismatch")
                self.assertEqual([call["model"] for call in calls], ["pro-test"] * len(rewrites))
                self.assertTrue(all(call["timeout"] == 30.0 for call in calls))
                self.assertEqual(factory_args[0]["max_retries"], 0)
                if len(calls) == 2:
                    self.assertIn("增长或下降方向", calls[1]["messages"][1]["content"])

    def test_pro_repair_does_not_retry_ambiguity_numeric_leak_or_other_modifiers(self):
        source = "2025年比2024年按产品比较销量下降最多的有哪些？"
        correct = source.replace("按产品", "按客户")
        cases = (
            ("改成按客户比较", correct + "，备注987654", True, "context_numeric_leak"),
            ("改成按客户比较", correct, False, "context_ambiguous"),
            ("改成 Keycode144894154", source, True, "context_contract_mismatch"),
        )
        for current, standalone, used, code in cases:
            calls = []
            def create(**request):
                calls.append(request)
                payload = {"standalone_question": standalone, "used_context": used, "reason": "fixture", "confidence": .99}
                return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
            resolver = DeepSeekContextResolver(api_key="test", base_url="", model="flash-test", pro_model="pro-test",
                client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
            with self.subTest(current=current, code=code), self.assertRaises(ChangxiangAIQueryError) as caught:
                resolver.resolve(current, messages=previous(source), now=NOW)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual([call["model"] for call in calls], ["pro-test"])

    def test_flash_then_pro_does_not_add_a_third_attempt_for_short_modifier(self):
        calls = []
        def create(**request):
            calls.append(request)
            payload = {"standalone_question": "2025年比2024年按产品比较销售额下降最多的有哪些？",
                       "used_context": True, "reason": "fixture", "confidence": .99}
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        resolver = DeepSeekContextResolver(api_key="test", base_url="", model="flash-test", pro_model="pro-test",
            client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        with self.assertRaises(ChangxiangAIQueryError):
            resolver.resolve("再看下降最多的", messages=previous("2025年比2024年按产品比较销量差额"), now=NOW)
        self.assertEqual([call["model"] for call in calls], ["flash-test", "pro-test"])

    def test_modifier_inheritance_does_not_authorize_hidden_or_trimmed_resolved_scope(self):
        history = previous("按产品比较", resolved_question="2025年比2024年 Sainsbury 按产品比较销量差额")
        for change in ("old_policy", "access", "budget"):
            hidden = deepcopy(history)
            if change == "old_policy":
                hidden[-1]["result"]["business_policy_version"] = "old"
            elif change == "access":
                hidden[-1]["context_excluded"] = True
            else:
                hidden[-1]["content"] = "资料" * 500
            with self.subTest(change=change), patch(
                "portal_tools.changxiang_ai_query.context.MAX_CONTEXT_CHARS", 300 if change == "budget" else 24000
            ):
                self.assertNotIn("2025", _approved_numeric_tokens("再看下降最多的", hidden, now=NOW))
                with self.assertRaises(ChangxiangAIQueryError) as caught:
                    validate("再看下降最多的", "2025年比2024年 Sainsbury 按产品比较销量下降最多的有哪些？", hidden)
                self.assertEqual(caught.exception.code, "context_numeric_leak")

    def test_complete_new_request_does_not_inherit_previous_comparison_slots(self):
        history = previous("2025年比2024年 Sainsbury 按产品比较销量差额", query_filters=["客户：Sainsbury"])
        question = "今年 KMART 按客户统计销售额是多少？"
        resolver = DeepSeekContextResolver(api_key="", base_url="", model="")
        result = resolver.resolve(question, messages=history, now=NOW)
        self.assertEqual(result.standalone_question, question)
        self.assertFalse(result.used_context)

    def test_each_explicit_slot_edit_keeps_other_verified_conditions(self):
        original = "2025年 Sainsbury Keycode144894138 的销量是多少？"
        history = previous(original, query_filters=["客户：Sainsbury"])
        cases = (
            ("改成144894154", original.replace("144894138", "144894154")),
            ("改成2024年", original.replace("2025", "2024")),
            ("只看KMART", original.replace("Sainsbury", "KMART")),
            ("改成销售额", original.replace("销量", "销售额")),
        )
        for current, correct in cases:
            with self.subTest(current=current):
                self.assertEqual(validate(current, correct, history).standalone_question, correct)
                wrong = (correct.replace("的销量", "的销售额") if "销量" in correct else correct.replace("Sainsbury", "KMART"))
                with self.assertRaises(ChangxiangAIQueryError):
                    validate(current, wrong, history)
                with self.assertRaises(ChangxiangAIQueryError):
                    validate(current, correct.replace("Keycode144894138", "").replace("Keycode144894154", ""), history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成144894154", "2025年 KMART Keycode144894154 的销量是多少？", history)

    def test_customer_edit_cannot_change_period_or_expand_unfiltered_customer_scope(self):
        history = previous("今年 Sainsbury 的销量是多少？", query_filters=["客户：Sainsbury"])
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看KMART", "KMART 的销量是多少？", history)
        all_customers = previous("今年按产品统计销量", query_filters=["客户：全部"])
        validate("改成销售额", "今年按产品统计销售额", all_customers)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", "今年 Sainsbury 按产品统计销售额", all_customers)
        validate("只看全部客户", "今年的销量是多少？", history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("只看全部客户", "今年 Sainsbury 的销量是多少？", history)

    def test_identifier_sets_are_preserved_and_ambiguous_single_replacement_is_rejected(self):
        original = "2025年 Sainsbury Keycode K1 和 K2 按产品统计销量"
        history = previous(original)
        validate("改成销售额", original.replace("销量", "销售额"), history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", original.replace(" 和 K2", "").replace("销量", "销售额"), history)
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            validate("改成 Keycode K3", original.replace("K1 和 K2", "K3"), history)
        self.assertEqual(caught.exception.code, "context_ambiguous")
        validate("全部改成 Keycode K3", original.replace("K1 和 K2", "K3"), history)
        validate("只看 Keycode K1", original.replace(" 和 K2", ""), history)
        with_po = previous("2025年 Sainsbury Keycode K1 和 PO P2 的销量是多少？")
        validate("改成 Keycode K3", "2025年 Sainsbury Keycode K3 和 PO P2 的销量是多少？", with_po)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成 Keycode K3", "2025年 Sainsbury Keycode K3 的销量是多少？", with_po)

    def test_customer_role_suffix_edit_keeps_query_scope_and_explicit_names(self):
        history = previous("2025年 Sainsbury Keycode 144894138 的销量是多少？")
        correct = "2025年 AH Keycode 144894138 的销量是多少？"
        for current in ("只看 AH 客户", "限定 AH 客户", "改成客户 AH 客户"):
            with self.subTest(current=current):
                validate(current, correct, history)
                for wrong in (correct.replace("AH", "KMART"), correct.replace("2025年", "今年"),
                              correct.replace("Keycode 144894138", ""), correct.replace("销量", "销售额")):
                    with self.subTest(wrong=wrong), self.assertRaises(ChangxiangAIQueryError):
                        validate(current, wrong, history)
        from portal_tools.changxiang_ai_query.context import _customer_edit
        for current in ('只看“AH 客户”', '只看客户名称为 AH 客户', '限定客户编号：AH 客户'):
            with self.subTest(current=current):
                self.assertEqual(_customer_edit(current), 'ah 客户')
        self.assertEqual(_customer_edit('只看客户名称为全部客户'), '全部客户')
        self.assertEqual(_customer_edit('只看“全部客户”'), '全部客户')
        for current in ('只看重点客户', '只看“重点客户”', '只看客户名称为重点客户'):
            with self.subTest(current=current):
                self.assertEqual(_customer_edit(current), '重点客户')
                validate(current, "2025年客户：重点客户 Keycode 144894138 的销量是多少？", history)
                with self.assertRaises(ChangxiangAIQueryError):
                    validate(current, "2025年客户：重点 Keycode 144894138 的销量是多少？", history)

    def test_implicit_chinese_customer_cannot_disappear_during_metric_edit(self):
        history = previous("华润万家今年销量是多少？")
        validate("改成销售额", "华润万家今年销售额是多少？", history)
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            validate("改成销售额", "今年销售额是多少？", history)
        self.assertEqual(caught.exception.code, "context_contract_mismatch")

    def test_explicit_partial_identifier_replacement_keeps_untouched_members(self):
        for label, old, untouched, new in (("Keycode", "K1", "K2", "K3"),
                                          ("Keycode", "144894138", "144894154", "145874112"),
                                          ("PO", "2823750", "2826749", "2821084")):
            original = f"2025年 Sainsbury {label} {old} 和 {untouched} 按产品统计销量"
            correct = original.replace(old, new)
            for current in (f"改成 {label} {new}，替换原来的 {label} {old}",
                            f"把 {label} {old} 改成 {label} {new}",
                            f"将 {label} {old} 替换为 {new}",
                            f"把 {old} 改成 {new}"):
                with self.subTest(current=current):
                    self.assertTrue(requires_previous_context(current, messages=previous(original)))
                    validate(current, correct, previous(original))
                    validate(current, correct.replace(f"{new} 和 {untouched}", f"{untouched} 和 {new}"), previous(original))
                    for wrong in (original.replace(untouched, new), correct.replace(f" 和 {untouched}", ""), original):
                        with self.subTest(wrong=wrong), self.assertRaises(ChangxiangAIQueryError):
                            validate(current, wrong, previous(original))

    def test_partial_identifier_edit_cannot_guess_old_target_or_reverse_relationship(self):
        original = "2025年 Sainsbury Keycode 144894138 和 144894154 按产品统计销量"
        correct = original.replace("144894138", "145874112")
        cases = (
            "把 Keycode 99999999 改成 Keycode 145874112",
            "把 Keycode 145874112 改成 Keycode 144894138",
            "把 Keycode 144894138 改成 PO 145874112",
            "把 Keycode 144894138 和 144894154 分别改成 Keycode 145874112",
        )
        for current in cases:
            with self.subTest(current=current), self.assertRaises(ChangxiangAIQueryError) as caught:
                validate(current, correct, previous(original))
            self.assertEqual(caught.exception.code, "context_ambiguous")
        resolver = DeepSeekContextResolver(api_key="", base_url="", model="")
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            resolver.resolve("把 Keycode 144894138 改成 Keycode 145874112", messages=(), now=NOW)
        self.assertEqual(caught.exception.code, "context_ambiguous")

    def test_partial_replacement_accepts_explicit_preservation_suffix_without_changing_other_item(self):
        original = "2026年9月 Keycode43754205 和 43756353 分别的销量是多少？"
        correct = "2026年9月 Keycode43751136 和 43756353 分别的销量是多少？"
        history = previous(original)
        current = "把 Keycode43754205 改成43751136，另一款不变"
        for phrase in (current, "把 Keycode 43754205 改成 43751136，另一款不变",
                       "改成Keycode43751136，替换原来的Keycode43754205，其余编号保持不变"):
            with self.subTest(phrase=phrase):
                validate(phrase, correct, history)
                for wrong in (correct.replace("43756353", "43754205"),
                              correct.replace(" 和 43756353", ""), original):
                    with self.subTest(wrong=wrong), self.assertRaises(ChangxiangAIQueryError):
                        validate(phrase, wrong, history)
        calls = []
        def create(**request):
            calls.append(request)
            payload = {"standalone_question": correct, "used_context": True, "reason": "partial replacement", "confidence": .99}
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        resolver = DeepSeekContextResolver(api_key="test", base_url="", model="flash-test", pro_model="pro-test",
            client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        self.assertEqual(resolver.resolve(current, messages=history, now=NOW).standalone_question, correct)
        self.assertEqual(len(calls), 0)
        for phrase in (
            "全部改成 Keycode43751136，另一款不变",
            "改成 Keycode43751136，另一款不变",
            "把 Keycode43754205 改成43751136，另一款改成144894138",
            "把 Keycode43754205 改成43751136，客户改成AH，另一款不变",
            "把 Keycode43754205 改成43751136，把 Keycode43756353 改成144894138，其他不变",
        ):
            with self.subTest(phrase=phrase), self.assertRaises(ChangxiangAIQueryError) as caught:
                validate(phrase, correct, history)
            self.assertEqual(caught.exception.code, "context_ambiguous")

    def test_whole_identifier_set_replacement_is_distinct_from_partial_replacement(self):
        original = "2025年 Sainsbury Keycode 144894138 和 144894154 按产品统计销量"
        current = "全部改成 Keycode 145874112 和 145874113"
        correct = original.replace("144894138 和 144894154", "145874112 和 145874113")
        validate(current, correct, previous(original))
        with self.assertRaises(ChangxiangAIQueryError):
            validate(current, correct.replace("145874113", "144894154"), previous(original))
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            validate("全部改成 Keycode 145874112，替换原来的 Keycode 144894138", correct, previous(original))
        self.assertEqual(caught.exception.code, "context_ambiguous")
        both_kinds = previous(original.replace(" 按产品", "，PO 144894138 按产品"))
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            validate("把 144894138 改成 145874112", correct, both_kinds)
        self.assertEqual(caught.exception.code, "context_ambiguous")

    def test_two_comparison_periods_require_unambiguous_replacement(self):
        history = previous("2025年比2024年 Sainsbury 按产品比较销量差额")
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            validate("改成去年", "去年 Sainsbury 按产品统计销量", history)
        self.assertEqual(caught.exception.code, "context_ambiguous")
        correct = "2024年比2023年 Sainsbury 按产品比较销量差额"
        validate("改成2024年比2023年", correct, history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成2024年比2023年", correct.replace("2024年比2023年", "2023年比2024年"), history)

    def test_undated_history_scope_cannot_be_changed_by_metric_edit(self):
        history = previous("Sainsbury Keycode144894138 历史累计销量是多少？")
        validate("改成销售额", "Sainsbury Keycode144894138 历史累计销售额是多少？", history)
        for rewrite in ("Sainsbury Keycode144894138 未来销售额是多少？", "Sainsbury Keycode144894138 销售额是多少？"):
            with self.subTest(rewrite=rewrite), self.assertRaises(ChangxiangAIQueryError):
                validate("改成销售额", rewrite, history)

    def test_most_least_high_low_and_explicit_sort_override_previous_selection(self):
        cases = (
            ("2025年比2024年按产品比较销量下降最多的有哪些？", "再看下降最少的", "下降最多", "下降最少"),
            ("2025年比2024年按产品比较销量增长最多的有哪些？", "再看增长最少的", "增长最多", "增长最少"),
            ("今年销量最高的客户是谁？", "再看最低的", "最高", "最低"),
            ("今年按产品统计销量，按数量降序排列", "改成升序", "降序", "升序"),
        )
        for original, current, old, new in cases:
            with self.subTest(current=current):
                correct = original.replace(old, new)
                validate(current, correct, previous(original))
                with self.assertRaises(ChangxiangAIQueryError):
                    validate(current, original, previous(original))
        history = previous("今年销量最高的客户是谁？")
        validate("改成销售额", "今年销售额最高的客户是谁？", history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成销售额", "今年销售额最低的客户是谁？", history)

    def test_rank_count_natural_entity_phrasings_are_equivalent(self):
        history = previous("今年销量前五的产品是什么？")
        for current, correct in (("改成前三名", "今年销量排名前三名的产品是什么？"),
                                 ("改成销售额", "今年销售额排名前五名的产品是什么？")):
            with self.subTest(current=current):
                validate(current, correct, history)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("改成前三名", "今年销量前五的产品是什么？", history)

    def test_bottom_n_and_trend_edits_preserve_selection_meaning(self):
        cases = (
            ("今年销量前五名的产品是什么？", "改成倒数三名", "今年销量倒数三名的产品是什么？"),
            ("今年销量前五名的产品是什么？", "改成后三名", "今年销量后三名的产品是什么？"),
            ("2025年比2024年销量下降前五名的产品是什么？", "再看增长的",
             "2025年比2024年销量增长前五名的产品是什么？"),
        )
        for original, current, correct in cases:
            with self.subTest(current=current):
                validate(current, correct, previous(original))
                with self.assertRaises(ChangxiangAIQueryError):
                    validate(current, correct + "，按差额升序" if "增长" in correct else correct.replace("倒数三", "前三").replace("后三", "前三"), previous(original))

    def comparison_sections(self):
        from tests.test_changxiang_ai_compound_presentation import history, presented
        messages = history()
        sections = messages[-1]["result"]["report_sections"]
        sections[0]["question"] = "2025年比2024年 Sainsbury 按产品比较销量差额"
        sections[1]["question"] = "2024年比2023年 Sainsbury 按产品比较销售额差额"
        return presented(messages)

    def test_section_selection_precedes_edit_and_binds_its_complete_scope(self):
        messages = self.comparison_sections()
        correct = "2024年比2023年 Sainsbury 按客户比较销售额差额"
        for current in ("第二项改成按客户比较", "金额榜改成按客户比较"):
            with self.subTest(current=current):
                self.assertTrue(requires_previous_context(current, messages=messages))
                validate(current, correct, messages)
                for wrong in (correct.replace("销售额", "销量"), correct.replace("按客户", "按产品"),
                              correct.replace("2024年比2023年", "2025年比2024年")):
                    with self.subTest(wrong=wrong), self.assertRaises(ChangxiangAIQueryError):
                        validate(current, wrong, messages)

    def test_selected_section_is_explicit_in_model_prompt_before_rewriting(self):
        messages = self.comparison_sections()
        correct = "2024年比2023年 Sainsbury 按客户比较销售额差额"
        calls = []
        def create(**request):
            calls.append(request)
            payload = {"standalone_question": correct, "used_context": True, "reason": "selected section", "confidence": .99}
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
        resolver = DeepSeekContextResolver(api_key="test", base_url="", model="flash-test", pro_model="pro-test",
            client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
        result = resolver.resolve("第二项改成按客户比较", messages=messages, now=NOW)
        self.assertEqual(result.standalone_question, correct)
        self.assertEqual(len(calls), 1)
        selected_hint = calls[0]["messages"][1]["content"].split("本次已唯一选定分项，其实际问题（不可改用其他分项）：", 1)[1]
        self.assertEqual(selected_hint, "2024年比2023年 Sainsbury 按产品比较销售额差额")

    def test_invalid_ambiguous_or_unavailable_section_cannot_supply_scope(self):
        messages = self.comparison_sections()
        correct = "2024年比2023年 Sainsbury 按客户比较销售额差额"
        for current in ("第九项改成按客户比较", "第一项和第二项改成按客户比较", "改成按客户比较"):
            with self.subTest(current=current), self.assertRaises(ChangxiangAIQueryError) as caught:
                validate(current, correct, messages)
            self.assertEqual(caught.exception.code, "context_ambiguous")
        for field, value in (("business_policy_version", "old"), ("context_excluded", True), ("error_code", "query_timeout")):
            unavailable = deepcopy(messages)
            section = unavailable[-1]["result"]["report_sections"][1]
            section["result"][field] = value
            with self.subTest(field=field), self.assertRaises(ChangxiangAIQueryError):
                validate("第二项改成按客户比较", correct, unavailable)
        resolver = DeepSeekContextResolver(api_key="", base_url="", model="")
        with self.assertRaises(ChangxiangAIQueryError) as caught:
            resolver.resolve("第二项改成按客户比较", messages=(), now=NOW)
        self.assertEqual(caught.exception.code, "context_ambiguous")

    def test_clarification_text_is_retained_only_for_current_allowed_errors(self):
        for code in ("query_clarification_needed", "context_ambiguous"):
            messages = pending(code)
            self.assertTrue(requires_previous_context("Sainsbury", messages=messages))
            self.assertIn("请指定要查询的客户", _compact_context(messages))
            validate("Sainsbury", "今年 Sainsbury 的销售额是多少？", messages)
            with self.assertRaises(ChangxiangAIQueryError):
                validate("Sainsbury", "今年 KMART 的销售额是多少？", messages)
        for code in ("source_ambiguous", "source_incomplete", "query_timeout", "unsupported_intent"):
            messages = pending(code)
            self.assertFalse(requires_previous_context("Sainsbury", messages=messages))
            self.assertNotIn("请指定要查询的客户", _compact_context(messages))
        self.assertFalse(requires_previous_context("Sainsbury", messages=previous()))
        messages = pending(); messages[-1]["result"]["business_policy_version"] = "old"
        self.assertFalse(requires_previous_context("Sainsbury", messages=messages))

    def test_unrelated_old_invalid_time_does_not_block_numeric_authorization(self):
        history = previous("2025年Q2与Q3同比，另按季度查看？") + previous("今年 KMART 的销量是多少？")
        from portal_tools.changxiang_ai_query import business_reports
        original = business_reports.resolved_report_windows
        def resolve(question, *, now):
            if "另按季度" in question:
                raise ChangxiangAIQueryError("请澄清季度", code="query_clarification_needed")
            return original(question, now=now)
        with patch.object(business_reports, "resolved_report_windows", resolve):
            validate("改成销售额", "今年 KMART 的销售额是多少？", history)

    def test_pending_clarification_from_different_access_is_excluded(self):
        messages = pending()
        messages[-1]["result"]["access_policy_fingerprint"] = access_fingerprint(True)
        view = _history(SimpleNamespace(current_user_is_admin=lambda: False), messages)
        self.assertFalse(requires_previous_context("Sainsbury", messages=view))
        self.assertNotIn("请指定要查询的客户", _compact_context(view))

    def ranking(self, **changes):
        return previous("今年销量最高的两个产品是什么？", record_count=2,
                        record_columns=[{"key": "keycode", "label": "Keycode"}, {"key": "rank", "label": "排名"}],
                        records=[{"keycode": "11111111", "rank": "1", "unit": "PCS"},
                                 {"keycode": "22222222", "rank": "2", "unit": "PCS"}], **changes)

    def test_ordinal_is_bound_to_latest_complete_unique_result(self):
        messages = self.ranking()
        validate("第二个产品呢", "keycode 22222222 今年的销量是多少？", messages)
        with self.assertRaises(ChangxiangAIQueryError):
            validate("第二个产品呢", "keycode 11111111 今年的销量是多少？", messages)
        with self.assertRaisesRegex(ChangxiangAIQueryError, "keycode 22222222"):
            validate("第二个产品呢", "今年销量排名第2的产品是什么？", messages)
        invalid = []
        partial = deepcopy(messages); partial[-1]["result"]["verification_status"] = "insufficient"; invalid.append(partial)
        truncated = deepcopy(messages); truncated[-1]["result"]["record_count"] = 21; invalid.append(truncated)
        tied = deepcopy(messages); tied[-1]["result"]["records"][1]["rank"] = "1"; invalid.append(tied)
        currency = deepcopy(messages); currency[-1]["result"]["records"][1]["unit"] = "SETS"; invalid.append(currency)
        invalid.append(messages + pending("query_timeout"))
        invalid.append(messages + [{"role": "user", "content": "另一个产品的销量？"}])
        for history in invalid:
            with self.subTest(history=history), self.assertRaises(ChangxiangAIQueryError) as caught:
                validate("第二个产品呢", "keycode 22222222 今年的销量是多少？", history)
            self.assertEqual(caught.exception.code, "context_ambiguous")

    def test_budget_is_valid_json_prioritizes_recent_turn_and_limits_numeric_evidence(self):
        history = previous("keycode 88888888 的销量？")
        for index in range(5):
            history += previous(f"客户 A 的销售额是多少（第{index}轮记录）？")
        history += previous("今年的产品销量是多少？", record_columns=[{"key": "keycode", "label": "Keycode"}],
                            record_count=30, records=[{"keycode": str(20000000+n), "name": "长资料" * 100} for n in range(30)])
        with patch("portal_tools.changxiang_ai_query.context.MAX_CONTEXT_CHARS", 1800):
            encoded = _compact_context(history)
            items = json.loads(encoded)
            self.assertLessEqual(len(encoded), 1800)
            self.assertEqual(items[-2]["question"], "今年的产品销量是多少？")
            self.assertFalse(items[-1]["records_complete"])
            numbers = _approved_numeric_tokens("第二个产品呢", history, now=NOW)
            self.assertNotIn("88888888", numbers)
            self.assertNotIn("20000029", numbers)
            for number in numbers & {str(20000000+n) for n in range(30)}:
                self.assertIn(number, encoded)

    def test_resolved_question_can_carry_scope_but_old_or_forbidden_results_cannot(self):
        history = previous("销售额", resolved_question="2025年 Sainsbury 的销售额是多少？")
        self.assertIn("2025年 Sainsbury", _compact_context(history))
        self.assertIn("2025", _approved_numeric_tokens("只看第二个客户", history, now=NOW))
        for field, value in (("business_policy_version", "old"), ("access_policy_fingerprint", access_fingerprint(True))):
            hidden = deepcopy(history); hidden[-1]["result"][field] = value
            view = present_messages(hidden, business_policy_version=VERSION,
                                    access_policy_fingerprint=access_fingerprint(False), administrator=False)
            self.assertNotIn("2025年 Sainsbury", _compact_context(view))
            self.assertNotIn("2025", _approved_numeric_tokens("改成销量", view, now=NOW))

    def test_client_retries_are_disabled_and_prompt_has_server_calendar(self):
        factory_kwargs, calls = [], []
        payload = {"standalone_question": "2025年 KMART 的销量是多少？", "used_context": True, "reason": "年份变更", "confidence": .99}
        def factory(**kwargs):
            factory_kwargs.append(kwargs)
            def create(**request):
                calls.append(request)
                return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
            return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        resolver = DeepSeekContextResolver(api_key="test", base_url="", model="test", client_factory=factory)
        self.assertEqual(resolver.resolve("去年", messages=previous(), now=NOW).standalone_question, payload["standalone_question"])
        self.assertEqual(factory_kwargs[0]["max_retries"], 0)
        self.assertIn("2026-09-29", calls[0]["messages"][1]["content"])
        payload["standalone_question"] = "keycode 22222222 今年的销量是多少？"
        self.assertEqual(resolver.resolve("第二个产品呢", messages=self.ranking(), now=NOW).standalone_question,
                         payload["standalone_question"])
        ordinal_prompt = calls[-1]["messages"][1]["content"]
        self.assertIn("必须明确包含筛选“keycode 22222222”", ordinal_prompt)
        self.assertIn("不能重新排名", ordinal_prompt)


class ContextRouteGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.path = ensure_store(Path(temp.name) / "conversations.db")
        self.store = ConversationStore(self.path)
        self.parse_error = None
        self.resolve_error = None
        self.parsed, self.resolved = [], []
        self.standalone = "2025年 Sainsbury 的销售额是多少？"
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        for endpoint in ("index", "account_workbench", "account_history", "account_password", "admin_users", "login", "logout", "favicon", "changxiang_mirror_home"):
            app.add_url_rule("/_test/" + endpoint, endpoint=endpoint, view_func=lambda: "stub")
        outer = self
        class Service:
            def overview(self): return {"ready": True, "reason": "", "cutoff_label": "test"}
            def answer(self, intent, *, now): return QueryAnswer(intent="stock_lookup", answer="结果", facts=(), evidence=(), warnings=(), cutoff_label="test", source_generation="test")
        class Resolver:
            last_first_token_ms = last_total_duration_ms = 0
            def resolve(self, question, *, messages, now=None):
                outer.resolved.append((question, messages, now))
                if outer.resolve_error:
                    raise ChangxiangAIQueryError("请补充客户。", code=outer.resolve_error)
                return ContextRewrite(outer.standalone, True, "补充条件", .99)
        def parse(question):
            outer.parsed.append(question)
            if outer.parse_error:
                raise ChangxiangAIQueryError("请指定要查询的客户。", code=outer.parse_error)
            return QueryIntent("stock_lookup", keycode="KC1")
        register_changxiang_ai_query_routes(app, ChangxiangAIQueryRouteDeps(
            state_dir=Path(temp.name), require_feature_access=lambda *_: None, request_next_target=lambda: "/ai-query",
            base_template_context=lambda *_: {}, script_directory=lambda: {}, csrf_token=lambda: "test-csrf",
            assistant_ready_status=lambda: (True, ""), assistant_api_key=lambda: "test", assistant_base_url=lambda: "",
            assistant_model=lambda: "test", assistant_provider_name=lambda: "test", now_provider=lambda: NOW,
            conversation_db_path=self.path, current_user_id=lambda: 1, current_user_is_admin=lambda: False,
            intent_parser=parse, service_factory=lambda _: Service(), context_resolver_factory=lambda **_: Resolver()))
        self.client = app.test_client()

    def post(self, question, conversation=""):
        return self.client.post("/ai-query", data={"csrf_token": "test-csrf", "conversation_id": conversation, "question": question})

    def conversation(self): return self.store.list_conversations(user_id=1)[0]["id"]

    def test_bare_followup_without_history_never_reaches_query(self):
        for question in ("去年", "那去年呢", "改成销售额", "第二个产品呢"):
            self.assertEqual(self.post(question).status_code, 400)
        self.assertEqual(self.parsed, [])

    def test_complete_modifier_can_start_a_new_conversation(self):
        questions = ("只看最近一个月 Sainsbury 的销量", "今年销售额第一名的客户是谁？", "2025年销量第一名的产品是什么？")
        for question in questions:
            self.assertEqual(self.post(question).status_code, 303)
        self.assertEqual(self.parsed, list(questions))
        self.assertEqual(self.resolved, [])

    def test_pending_customer_reply_cannot_fall_back_to_bare_parse(self):
        self.parse_error = "query_clarification_needed"
        self.assertEqual(self.post("今年的销售额是多少？").status_code, 400)
        self.parse_error = None; self.resolve_error = "context_request_failed"
        response = self.post("Sainsbury", self.conversation())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.parsed, ["今年的销售额是多少？"])
        self.assertEqual(self.resolved[-1][2], NOW)
        compact = _compact_context(self.resolved[-1][1])
        self.assertIn("请指定要查询的客户", compact)

    def test_successful_rewrite_persists_effective_question_with_policy_and_access(self):
        self.assertEqual(self.post("今年 KMART 的销售额是多少？").status_code, 303)
        response = self.post("去年", self.conversation())
        self.assertEqual(response.status_code, 303)
        result = self.store.list_messages(user_id=1, conversation_id=self.conversation())[-1]["result"]
        self.assertEqual(result["resolved_question"], self.standalone)
        self.assertEqual(result["business_policy_version"], VERSION)
        self.assertEqual(result["access_policy_fingerprint"], access_fingerprint(False))


if __name__ == "__main__":
    unittest.main()
