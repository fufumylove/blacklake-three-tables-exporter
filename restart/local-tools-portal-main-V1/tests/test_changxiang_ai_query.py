from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from portal_tools.changxiang_ai_query.routes import (
    ChangxiangAIQueryRouteDeps,
    register_changxiang_ai_query_routes,
)
from portal_tools.changxiang_ai_query.context import ContextRewrite
from portal_tools.changxiang_ai_query.service import (
    FIXED_LOOKUP_SPECS,
    FIXED_SUMMARY_SPECS,
    SUPPORTED_INTENTS,
    ChangxiangAIQueryError,
    ChangxiangAIQueryService,
    DeepSeekIntentParser,
    QueryAnswer,
    QueryIntent,
)
from portal_tools.changxiang_ai_query.store import ConversationStore, ensure_store
from portal_tools.q8_data.active_catalog import ActiveModule


def _module(table: str, *, generation: str, activated_at: float) -> ActiveModule:
    return ActiveModule(
        module_key=f"{table}::{table}",
        generation_id=generation,
        table_name=table,
        module_name=table,
        row_count=0,
        fields=(),
        activated_at=activated_at,
    )


def _detail(
    parent_table: str,
    child_table: str,
    rid: str,
    rows: list[dict[str, object]],
) -> dict[str, object]:
    return {
        "detail_payload": {
            "module_name": parent_table,
            "rid": rid,
            "complete": True,
            "query_errors": {},
            "dataset": {
                "data": {
                    parent_table: {"data": {"rid": rid}},
                    child_table: {"data": rows},
                }
            },
        }
    }


class _FakeReader:
    def __init__(
        self,
        modules: list[ActiveModule],
        rows: dict[str, list[dict[str, object]]],
        details: dict[tuple[str, str], dict[str, object] | None],
    ) -> None:
        self.modules = tuple(modules)
        self.rows = rows
        self.details = details

    def catalog(self) -> tuple[ActiveModule, ...]:
        return self.modules

    def iter_active_rows(
        self,
        *,
        table_name: str,
        module_name: str,
        fetch_size: int = 1000,
    ):
        del module_name, fetch_size
        yield from self.rows.get(table_name, [])

    def read_active_detail_payload(self, module: ActiveModule, rid: str):
        return self.details.get((module.table_name, rid))


class _FakeCompletions:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=self.content))]
        )


class _FakeSequenceCompletions:
    def __init__(self, contents: list[str]) -> None:
        self.contents = list(contents)
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        content = self.contents.pop(0) if self.contents else ""
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))]
        )


class ChangxiangDeepSeekIntentParserTests(unittest.TestCase):
    def test_parser_sends_question_with_local_vocabulary_and_strict_contract(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "shipment_document_history",
                    "keycode": "KC-001",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        factory_calls: list[dict[str, object]] = []

        def factory(**kwargs):
            factory_calls.append(dict(kwargs))
            return SimpleNamespace(chat=SimpleNamespace(completions=completions))

        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="https://api.deepseek.example",
            model="deepseek-chat",
            client_factory=factory,
        )
        intent = parser.parse("出运单中 keycode KC-001 有几张记录？")

        self.assertEqual(intent, QueryIntent("shipment_document_history", "KC-001", True))
        self.assertEqual(factory_calls[0]["api_key"], "test-key")
        request = completions.calls[0]
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["temperature"], 0)
        self.assertEqual(request["max_tokens"], 800)
        user_prompt = request["messages"][-1]["content"]
        self.assertTrue(user_prompt.startswith("出运单中 keycode KC-001 有几张记录？"))
        self.assertIn("服务器本地业务词汇候选", user_prompt)
        self.assertIn('"table":"Items"', user_prompt)
        serialized = json.dumps(request["messages"], ensure_ascii=False)
        self.assertNotIn("ShippingQty", serialized)
        self.assertNotIn("SalesOrderNo", serialized)

    def test_parser_rejects_extra_fields_before_data_read(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "sales_next_delivery",
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                    "sql": "SELECT * FROM SalesOrders",
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "安全契约"):
            parser.parse("销售合同下一个交期有多少订单？")

    def test_parser_uses_flash_to_recognize_explicit_customer_po(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "customer_po_contents",
                    "keycode": "",
                    "order_no": "2643184",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("2643184这个PO关联哪些采购计划")

        self.assertEqual(
            intent,
            QueryIntent("customer_po_contents", order_no="2643184"),
        )
        self.assertEqual(len(completions.calls), 1)
        self.assertTrue(completions.calls[0]["stream"])
        self.assertEqual(
            completions.calls[0]["extra_body"], {"thinking": {"type": "disabled"}}
        )

    def test_parser_routes_open_natural_language_question_to_general_agent(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "general_database_agent",
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                    "search_groups": [],
                    "lookback_days": 0,
                    "lookahead_days": 0,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-v4-flash",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("8.15更新了多少订单")

        self.assertEqual(intent, QueryIntent("general_database_agent"))
        system_prompt = completions.calls[0]["messages"][0]["content"]
        self.assertIn("按创建/修改日期统计订单", system_prompt)
        self.assertIn("修改Q8", system_prompt)

    def test_parser_routes_new_fixed_lookup_vocabulary(self) -> None:
        cases = (
            ("采购计划 PP-1 状态", "purchase_plan_status", "order_no", "PP-1"),
            ("发票 INV-1 出运了吗", "shipment_status", "order_no", "INV-1"),
            ("TARGET 的客户资料", "customer_profile", "customer", "TARGET"),
            ("bright 这家工厂的资料", "supplier_profile", "supplier", "bright"),
            ("不锈钢饭盒的产品资料", "item_profile", "keycode", "不锈钢饭盒"),
            ("报价单 Q-1 的状态", "quotation_status", "order_no", "Q-1"),
            ("采购合同 PO-IR-1 的验货报告结果", "inspection_report_status", "order_no", "PO-IR-1"),
        )
        for question, intent_name, parameter, value in cases:
            with self.subTest(question=question):
                payload = {
                    "intent": intent_name,
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                    "search_groups": [],
                    "lookback_days": 0,
                    "lookahead_days": 0,
                }
                payload[parameter] = value
                completions = _FakeCompletions(json.dumps(payload, ensure_ascii=False))
                parser = DeepSeekIntentParser(
                    api_key="test-key",
                    base_url="",
                    model="deepseek-v4-flash",
                    client_factory=lambda **_kwargs: SimpleNamespace(
                        chat=SimpleNamespace(completions=completions)
                    ),
                )

                parsed = parser.parse(question)

                self.assertEqual(parsed.intent, intent_name)
                self.assertEqual(getattr(parsed, parameter), value)

    def test_parser_accepts_all_twenty_five_extended_business_intents(self) -> None:
        cases = (
            ("最近7天更新了多少销售订单", "sales_order_updates", {"days": 7}, 7),
            ("最近新增了多少销售订单", "sales_order_creations", {}, 7),
            ("最近30天销售订单金额", "sales_order_amount_window", {}, 30),
            ("TARGET 历史合同金额", "customer_sales_summary", {"customer": "TARGET"}, 0),
            ("销售订单状态分布", "sales_order_completion_summary", {}, 0),
            ("最近取消了哪些销售订单", "cancelled_sales_orders", {}, 30),
            ("bright 还有哪些未交采购订单", "supplier_open_orders", {"supplier": "bright"}, 0),
            ("哪些采购计划还没有采购合同", "purchase_plan_uncontracted", {}, 0),
            ("未来14天有哪些采购合同要交货", "purchase_due_window", {"days": 14}, 14),
            ("bright 历史采购额", "supplier_purchase_summary", {"supplier": "bright"}, 0),
            ("最近更新了多少采购订单", "purchase_order_updates", {}, 7),
            ("最近完成状态的出运单有哪些", "shipment_document_recent", {}, 30),
            ("TARGET 历史出运单金额", "customer_shipment_document_summary", {"customer": "TARGET"}, 0),
            ("未来20天出运计划", "shipping_plan_window", {"days": 20}, 20),
            ("最近有哪些产品入库单", "warehouse_inbound_recent", {}, 30),
            ("最近有哪些产品出库单", "warehouse_outbound_recent", {}, 30),
            ("TARGET 历史回款金额", "customer_income_summary", {"customer": "TARGET"}, 0),
            ("bright 历史付款金额", "supplier_payment_summary", {"supplier": "bright"}, 0),
            ("开票编号 BN-1 的状态", "billing_notice_status", {"order_no": "BN-1"}, 0),
            ("发票 INV-1 的结汇单据", "settlement_document_status", {"order_no": "INV-1"}, 0),
            ("退税编号 ER-1 的状态", "export_rebate_status", {"order_no": "ER-1"}, 0),
            ("销售合同 SO-1 的利润", "order_profit_summary", {"order_no": "SO-1"}, 0),
            ("客诉 C-1 处理到哪里", "complaint_status", {"order_no": "C-1"}, 0),
            ("寄样运单 TNT-S-1 到了吗", "send_sample_status", {"order_no": "TNT-S-1"}, 0),
            ("收样运单 TNT-R-1 状态", "receive_sample_status", {"order_no": "TNT-R-1"}, 0),
        )
        last_prompt = ""
        for question, intent_name, parameters, expected_days in cases:
            with self.subTest(question=question):
                payload = {
                    "intent": intent_name,
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                    "search_groups": [],
                    "lookback_days": 0,
                    "lookahead_days": 0,
                }
                payload.update(parameters)
                completions = _FakeCompletions(json.dumps(payload, ensure_ascii=False))
                parser = DeepSeekIntentParser(
                    api_key="test-key",
                    base_url="",
                    model="deepseek-v4-flash",
                    client_factory=lambda **_kwargs: SimpleNamespace(
                        chat=SimpleNamespace(completions=completions)
                    ),
                )

                parsed = parser.parse(question)

                self.assertEqual(parsed.intent, intent_name)
                self.assertEqual(parsed.days, expected_days)
                for parameter, expected in parameters.items():
                    self.assertEqual(getattr(parsed, parameter), expected)
                last_prompt = completions.calls[0]["messages"][0]["content"]

        self.assertEqual(len(SUPPORTED_INTENTS), 51)
        retired = {"shipment_history", "shipment_schedule", "shipment_recent", "customer_shipment_summary", "next_delivery", "delivery_window"}
        for intent_name in SUPPORTED_INTENTS - retired:
            self.assertIn(intent_name, last_prompt)
        self.assertNotIn('"shipment_history|', last_prompt)

    def test_parser_does_not_treat_supplier_purchase_order_as_customer_po(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "purchase_order_status",
                    "keycode": "",
                    "order_no": "PO-FACTORY-1",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("供应商 PO PO-FACTORY-1 当前状态？")

        self.assertEqual(
            intent,
            QueryIntent("purchase_order_status", order_no="PO-FACTORY-1"),
        )
        self.assertEqual(len(completions.calls), 1)

    def test_parser_rejects_empty_model_output(self) -> None:
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=_FakeCompletions(""))
            ),
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "没有返回"):
            parser.parse("销售合同下一个交期有多少订单？")

    def test_parser_retries_one_empty_response_without_reading_business_data(self) -> None:
        completions = _FakeSequenceCompletions(
            [
                "",
                json.dumps(
                    {
                        "intent": "sales_next_delivery",
                        "keycode": "",
                        "order_no": "",
                        "customer": "",
                        "supplier": "",
                        "days": 0,
                        "include_today": True,
                    }
                ),
            ]
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("销售合同下一个交期有多少订单？")

        self.assertEqual(intent, QueryIntent("sales_next_delivery"))
        self.assertEqual(len(completions.calls), 2)

    def test_parser_repair_prompt_only_requests_contract_correction(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "sales_next_delivery",
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-v4-flash",
            repair_instruction="查询参数与意图冲突",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("销售合同下一个交期有多少订单？")

        self.assertEqual(intent, QueryIntent("sales_next_delivery"))
        repair_prompt = completions.calls[0]["messages"][-1]["content"]
        self.assertIn("服务器上一次已拒绝", repair_prompt)
        self.assertIn("未使用参数必须为空值", repair_prompt)
        self.assertIn("查询参数与意图冲突", repair_prompt)
        self.assertNotIn("ShippingQty", repair_prompt)

    def test_parser_rejects_non_string_keycode(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "shipment_document_history",
                    "keycode": 123456,
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "字段类型"):
            parser.parse("出运单中 keycode 123456 有几张记录？")

    def test_parser_applies_date_window_default_and_customer_filter(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "sales_delivery_window",
                    "keycode": "",
                    "order_no": "",
                    "customer": "Action",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("未来几天 Action 客户有哪些销售合同要交货？")

        self.assertEqual(intent.intent, "sales_delivery_window")
        self.assertEqual(intent.customer, "Action")
        self.assertEqual(intent.days, 7)

    def test_parser_understands_product_activity_as_bounded_search_groups(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "product_activity",
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                    "search_groups": [
                        ["不锈钢", "stainless steel", "stainless"],
                        ["饭盒", "餐盒", "便当盒", "lunch box", "lunchbox", "bento"],
                    ],
                    "lookback_days": 30,
                    "lookahead_days": 60,
                },
                ensure_ascii=False,
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("最近在出的不锈钢饭盒有哪些？")

        self.assertEqual(intent.intent, "product_activity")
        self.assertEqual(intent.lookback_days, 30)
        self.assertEqual(intent.lookahead_days, 60)
        self.assertEqual(intent.search_groups[0][0], "不锈钢")
        self.assertEqual(intent.search_groups[1][0], "饭盒")
        request_text = json.dumps(completions.calls[0]["messages"], ensure_ascii=False)
        self.assertIn("逻辑与条件", request_text)
        self.assertNotIn("SalesOrdersline", request_text)

    def test_parser_routes_recent_customer_orders_without_ai_ambiguity(self) -> None:
        completions = _FakeCompletions("should not be called")
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("最近 Sainsbury 出的订单是什么？")

        self.assertEqual(intent.intent, "customer_open_orders")
        self.assertEqual(intent.customer, "Sainsbury")
        self.assertEqual(completions.calls, [])

        follow_up = parser.parse("Sainsbury 的这些订单出货的产品是什么？")
        self.assertEqual(follow_up.intent, "general_database_agent")
        self.assertEqual(follow_up.customer, "")
        self.assertEqual(completions.calls, [])

    def test_parser_routes_customer_open_order_products_without_ai_ambiguity(self) -> None:
        completions = _FakeCompletions("should not be called")
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        intent = parser.parse("最近 Sainsbury 关联订单出货的产品是什么？")

        self.assertEqual(intent.intent, "general_database_agent")
        self.assertEqual(intent.customer, "")
        self.assertEqual(completions.calls, [])

    def test_parser_rejects_ungrouped_product_terms_before_data_read(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "product_activity",
                    "keycode": "",
                    "order_no": "",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                    "search_groups": ["不锈钢", "饭盒"],
                    "lookback_days": 30,
                    "lookahead_days": 60,
                },
                ensure_ascii=False,
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "同义词组"):
            parser.parse("最近在出的不锈钢饭盒有哪些？")

    def test_parser_rejects_parameters_not_allowed_for_intent(self) -> None:
        completions = _FakeCompletions(
            json.dumps(
                {
                    "intent": "stock_lookup",
                    "keycode": "KC-001",
                    "order_no": "DROP TABLE Stock",
                    "customer": "",
                    "supplier": "",
                    "days": 0,
                    "include_today": True,
                }
            )
        )
        parser = DeepSeekIntentParser(
            api_key="test-key",
            base_url="",
            model="deepseek-chat",
            client_factory=lambda **_kwargs: SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            ),
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "相互冲突"):
            parser.parse("KC-001 库存是多少？")


class ChangxiangAIQueryServiceTests(unittest.TestCase):
    def test_all_forty_five_intents_and_configured_fields_match_source_contract(self) -> None:
        contract_path = (
            Path(__file__).resolve().parents[1]
            / "portal_tools/q8_data/source_schema.json"
        )
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        source_fields: dict[str, set[str]] = {}
        module_names: dict[str, set[str]] = {}
        for module in contract["modules"]:
            table = str(module["table"])
            module_names.setdefault(table, set()).add(str(module["name"]))
            fields = source_fields.setdefault(table, set())
            for group in module.get("field_groups") or []:
                fields.update(
                    str(field.get("field") or "").strip()
                    for field in group.get("fields") or []
                    if str(field.get("field") or "").strip()
                )
        injected = {"rid", "sid", "ctime", "mtime", "username", "archived"}

        self.assertEqual(len(SUPPORTED_INTENTS), 51)
        self.assertEqual(len(FIXED_LOOKUP_SPECS), 14)
        self.assertEqual(len(FIXED_SUMMARY_SPECS), 20)
        self.assertFalse(set(FIXED_LOOKUP_SPECS) & set(FIXED_SUMMARY_SPECS))
        self.assertTrue(set(FIXED_LOOKUP_SPECS) <= SUPPORTED_INTENTS)
        self.assertTrue(set(FIXED_SUMMARY_SPECS) <= SUPPORTED_INTENTS)

        for intent_name, spec in FIXED_LOOKUP_SPECS.items():
            with self.subTest(intent=intent_name):
                available = source_fields[spec.table] | injected
                self.assertIn(spec.module_name, module_names[spec.table])
                self.assertTrue(set(spec.identifier_fields) & available)
                self.assertFalse(
                    {field for field, _label in spec.display_fields} - available
                )

        for intent_name, spec in FIXED_SUMMARY_SPECS.items():
            with self.subTest(intent=intent_name):
                available = source_fields[spec.table] | injected
                configured = {
                    spec.distinct_field,
                    spec.date_field,
                    spec.status_field,
                    spec.positive_field,
                    spec.blank_field,
                    spec.amount_field,
                    spec.currency_field,
                    *(field for _name, fields in spec.parameter_fields for field in fields),
                    *(field for field, _label in spec.display_fields),
                }
                configured.discard("")
                self.assertIn(spec.module_name, module_names[spec.table])
                self.assertFalse(configured - available)

    def test_all_fixed_lookups_cover_business_master_documents_and_finance(self) -> None:
        tables = (
            "PurchasePlans",
            "Shipments",
            "Customers",
            "Suppliers",
            "Items",
            "Quotations",
            "InspectionReports",
            "BillNotifies",
            "SettlementDocuments",
            "ExportRebates",
            "ProfitAccounting",
            "Complaints",
            "SendSamples",
            "ReceiveSamples",
        )
        reader = _FakeReader(
            [
                _module(table, generation=f"{table}-generation", activated_at=100)
                for table in tables
            ],
            {
                "PurchasePlans": [
                    {"rid": "pp-1", "PurchasePlanNo": "PP-1", "Status": "执行"}
                ],
                "Shipments": [
                    {"rid": "ship-1", "InvoiceNO": "INV-1", "ShipmentStatus": "已出货"}
                ],
                "Customers": [
                    {"rid": "customer-1", "CustomerNo": "C001", "CustomerShortName": "TARGET"}
                ],
                "Suppliers": [
                    {"rid": "supplier-1", "SupplierNo": "S001", "SupplierShortName": "bright"}
                ],
                "Items": [
                    {
                        "rid": "item-1",
                        "ItemNo": "43700001",
                        "CHNItemName": "不锈钢饭盒",
                        "ENGItemName": "Stainless steel lunch box",
                    }
                ],
                "Quotations": [
                    {"rid": "quote-1", "QuotationNo": "Q-1", "QuotationStatus": "有效"}
                ],
                "InspectionReports": [
                    {"rid": "ir-1", "PurchaseOrderNo": "PO-IR-1", "Results": "通过"}
                ],
                "BillNotifies": [
                    {"rid": "bill-1", "BillNotifyNo": "BN-1", "BilledAmount": "100"}
                ],
                "SettlementDocuments": [
                    {"rid": "settlement-1", "InvoiceNO": "INV-SET-1", "TotalSalesAmount": "200"}
                ],
                "ExportRebates": [
                    {"rid": "rebate-1", "ExportRebatesNo": "ER-1", "ExportRebatesed": "30"}
                ],
                "ProfitAccounting": [
                    {"rid": "profit-1", "SalesOrderNo": "SO-PROFIT-1", "Profit": "20"}
                ],
                "Complaints": [
                    {"rid": "complaint-1", "ComplaintNo": "C-1", "ProgressResult": "已处理"}
                ],
                "SendSamples": [
                    {"rid": "send-sample-1", "TNTNo": "TNT-S-1", "SendSampleStatus": "已签收"}
                ],
                "ReceiveSamples": [
                    {"rid": "receive-sample-1", "TNTNo": "TNT-R-1", "ReceiveSampleStatus": "已收样"}
                ],
            },
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )
        intents = (
            QueryIntent("purchase_plan_status", order_no="PP-1"),
            QueryIntent("shipment_status", order_no="INV-1"),
            QueryIntent("customer_profile", customer="TARGET"),
            QueryIntent("supplier_profile", supplier="bright"),
            QueryIntent("item_profile", keycode="不锈钢饭盒"),
            QueryIntent("quotation_status", order_no="Q-1"),
            QueryIntent("inspection_report_status", order_no="PO-IR-1"),
            QueryIntent("billing_notice_status", order_no="BN-1"),
            QueryIntent("settlement_document_status", order_no="INV-SET-1"),
            QueryIntent("export_rebate_status", order_no="ER-1"),
            QueryIntent("order_profit_summary", order_no="SO-PROFIT-1"),
            QueryIntent("complaint_status", order_no="C-1"),
            QueryIntent("send_sample_status", order_no="TNT-S-1"),
            QueryIntent("receive_sample_status", order_no="TNT-R-1"),
        )

        for intent in intents:
            with self.subTest(intent=intent.intent):
                result = service.answer(intent, now=datetime(2026, 8, 17, 9, 0))

                self.assertEqual(result.record_count, 1)
                self.assertEqual(result.facts[0]["value"], "1")
                self.assertIn("只读取畅想独立镜像", result.evidence[0])
                self.assertIn("未执行模型生成 SQL、写入或 Q8 请求", result.evidence[1])

    def test_all_eighteen_fixed_summaries_use_server_calculated_read_only_results(self) -> None:
        tables = (
            "SalesOrders",
            "PurchaseOrders",
            "PurchasePlans",
            "Shipments",
            "ShipingPlans",
            "GodownEntry",
            "DeliveryOrder",
            "Incomes",
            "Payments",
        )
        reader = _FakeReader(
            [
                _module(table, generation=f"{table}-generation", activated_at=1_786_400_000)
                for table in tables
            ],
            {
                "SalesOrders": [
                    {
                        "rid": "sales-1",
                        "SalesOrderNo": "SO-1",
                        "CustomerContractNo": "PO-1",
                        "CustomerNo": "C001",
                        "CustomerShortName": "TARGET",
                        "ctime": "2026-08-16 08:00:00",
                        "mtime": "2026-08-16 09:00:00",
                        "OrderDate": "2026-08-16",
                        "DeliveryDate": "2026-08-30",
                        "SalesOrderStatus": "执行",
                        "TotalSalesAmount": "100",
                        "Currency": "USD",
                    },
                    {
                        "rid": "sales-cancelled-1",
                        "SalesOrderNo": "SO-CANCEL-1",
                        "CustomerContractNo": "PO-CANCEL-1",
                        "CustomerNo": "C999",
                        "CustomerShortName": "OTHER",
                        "ctime": "2025-01-01 08:00:00",
                        "mtime": "2026-08-16 10:00:00",
                        "OrderDate": "2025-01-01",
                        "SalesOrderStatus": "取消",
                    },
                ],
                "PurchaseOrders": [
                    {
                        "rid": "purchase-1",
                        "PurchaseOrderNo": "PUR-1",
                        "SupplierNo": "S001",
                        "SupplierShortName": "bright",
                        "SalesOrderNo": "SO-1",
                        "mtime": "2026-08-16 09:00:00",
                        "OrderDate": "2026-08-10",
                        "ShippingDate": "2026-08-20",
                        "UnShippingQty": "5",
                        "PurchaseOrderStatus": "执行",
                        "TotalOrderAmount": "80",
                        "Currency": "CNY",
                    }
                ],
                "PurchasePlans": [
                    {
                        "rid": "plan-1",
                        "PurchasePlanNo": "PP-1",
                        "PurchaseOrderNo": "",
                        "CustomerNo": "C001",
                        "CustomerShortName": "TARGET",
                        "PurchShippingDate": "2026-08-20",
                        "PurchaseAmount": "70",
                        "PurchaseCurrency": "CNY",
                    }
                ],
                "Shipments": [
                    {
                        "rid": "shipment-1",
                        "InvoiceNO": "INV-1",
                        "ShipmentNO": "SHIP-1",
                        "CustomerNo": "C001",
                        "CustomerShortName": "TARGET",
                        "ShippingDate": "2026-08-16",
                        "ShipmentStatus": "已出货",
                        "TotalSalesAmount": "100",
                        "Currency": "USD",
                    }
                ],
                "ShipingPlans": [
                    {
                        "rid": "shipping-plan-1",
                        "InvoiceNO": "PLAN-INV-1",
                        "CustomerNo": "C001",
                        "CustomerShortName": "TARGET",
                        "ShippingDate": "2026-08-20",
                        "TotalSalesAmount": "100",
                        "Currency": "USD",
                    }
                ],
                "GodownEntry": [
                    {
                        "rid": "inbound-1",
                        "GodownEntryNo": "IN-1",
                        "GodownEntryDate": "2026-08-16",
                        "TotalQty": "5",
                        "Unit": "PCS",
                    }
                ],
                "DeliveryOrder": [
                    {
                        "rid": "outbound-1",
                        "DeliveryOrderNo": "OUT-1",
                        "DeliveryDate": "2026-08-16",
                        "OutedQTY": "5",
                        "Unit": "PCS",
                    }
                ],
                "Incomes": [
                    {
                        "rid": "income-1",
                        "ID": "INC-1",
                        "CustomerNo": "C001",
                        "CustomerShortName": "TARGET",
                        "Date": "2026-08-16",
                        "NetAmountExpected": "95",
                        "Currency": "USD",
                    }
                ],
                "Payments": [
                    {
                        "rid": "payment-1",
                        "ID": "PAY-1",
                        "SupplierNo": "S001",
                        "SupplierCorpName": "bright factory",
                        "Date": "2026-08-16",
                        "Amount": "80",
                        "Currency": "CNY",
                    }
                ],
            },
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )
        intents = (
            QueryIntent("sales_order_updates", customer="TARGET", days=7),
            QueryIntent("sales_order_creations", days=7),
            QueryIntent("sales_order_amount_window", days=30),
            QueryIntent("customer_sales_summary", customer="TARGET"),
            QueryIntent("sales_order_completion_summary", customer="TARGET"),
            QueryIntent("cancelled_sales_orders", days=30),
            QueryIntent("supplier_open_orders", supplier="bright"),
            QueryIntent("purchase_plan_uncontracted", customer="TARGET"),
            QueryIntent("purchase_due_window", supplier="bright", days=30),
            QueryIntent("supplier_purchase_summary", supplier="bright"),
            QueryIntent("purchase_order_updates", days=7),
            QueryIntent("shipment_document_recent", days=30),
            QueryIntent("customer_shipment_document_summary", customer="TARGET"),
            QueryIntent("shipping_plan_window", days=30),
            QueryIntent("warehouse_inbound_recent", days=30),
            QueryIntent("warehouse_outbound_recent", days=30),
            QueryIntent("customer_income_summary", customer="TARGET"),
            QueryIntent("supplier_payment_summary", supplier="bright"),
        )

        for intent in intents:
            with self.subTest(intent=intent.intent):
                result = service.answer(intent, now=datetime(2026, 8, 17, 9, 0))

                self.assertEqual(result.record_count, 1)
                expected_unit = (
                    "笔"
                    if intent.intent in {"customer_income_summary", "supplier_payment_summary"}
                    else "张"
                )
                self.assertEqual(result.facts[0]["value"], f"1 {expected_unit}")
                self.assertIn("只读取畅想独立镜像", result.evidence[0])
                self.assertIn("未执行模型生成 SQL、写入或 Q8 请求", result.evidence[1])
                self.assertTrue(result.query_plan)

    def test_customer_sales_summary_groups_currency_and_excludes_cancelled_orders(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {
                        "rid": "sales-usd",
                        "SalesOrderNo": "SO-USD",
                        "CustomerShortName": "TARGET",
                        "SalesOrderStatus": "执行",
                        "TotalSalesAmount": "100",
                        "Currency": "USD",
                    },
                    {
                        "rid": "sales-cny",
                        "SalesOrderNo": "SO-CNY",
                        "CustomerShortName": "TARGET",
                        "SalesOrderStatus": "完成",
                        "TotalSalesAmount": "200",
                        "Currency": "CNY",
                    },
                    {
                        "rid": "sales-cancelled",
                        "SalesOrderNo": "SO-CANCELLED",
                        "CustomerShortName": "TARGET",
                        "SalesOrderStatus": "取消",
                        "TotalSalesAmount": "999",
                        "Currency": "USD",
                    },
                ]
            },
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("customer_sales_summary", customer="TARGET"),
            now=datetime(2026, 8, 17, 9, 0),
        )

        self.assertEqual(result.record_count, 2)
        self.assertEqual(result.facts[1]["value"], "CNY 200；USD 100")
        self.assertNotIn("999", result.answer)
        self.assertTrue(any("排除取消" in item for item in result.query_filters))

    def test_fixed_summary_source_row_limit_fails_closed(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {"rid": "sales-1", "SalesOrderNo": "SO-1"},
                    {"rid": "sales-2", "SalesOrderNo": "SO-2"},
                ]
            },
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        with patch(
            "portal_tools.changxiang_ai_query.service.MAX_FIXED_SUMMARY_SOURCE_ROWS",
            1,
        ):
            with self.assertRaisesRegex(ChangxiangAIQueryError, "安全上限"):
                service.answer(
                    QueryIntent("sales_order_completion_summary"),
                    now=datetime(2026, 8, 17, 9, 0),
                )

    def test_shipment_history_counts_distinct_documents_and_completed_statuses(self) -> None:
        module = _module(
            "Shipments",
            generation="ship-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "Shipments": [
                    {"rid": "ship-1", "ShipmentStatus": "已出货", "ShippingDate": "2026-08-01"},
                    {"rid": "ship-2", "ShipmentStatus": "提单确认", "ShippingDate": ""},
                    {"rid": "ship-3", "ShipmentStatus": "待出货", "ShippingDate": ""},
                ]
            },
            {
                ("Shipments", "ship-1"): _detail(
                    "Shipments",
                    "ShipmentsLine",
                    "ship-1",
                    [
                        {"ItemNo": "KC-001", "ShippingQty": "2", "Unit": "pcs"},
                        {"ItemNo": "kc-001", "ShippingQty": "1", "Unit": "PCS"},
                    ],
                ),
                ("Shipments", "ship-2"): _detail(
                    "Shipments",
                    "ShipmentsLine",
                    "ship-2",
                    [{"ItemNo": "KC-001", "ShippingQty": "2", "Unit": "PCS"}],
                ),
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("shipment_document_history", "KC-001"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("匹配 2 张已完成状态的出运单", result.answer)
        self.assertIn("单证记载数量为 5 PCS", result.answer)
        self.assertEqual(result.facts[1]["value"], "3 条")
        self.assertIn("1/2", result.warnings[0])

    def test_next_delivery_skips_dates_with_no_positive_unshipped_lines(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {"rid": "so-fully-shipped", "DeliveryDate": "2026-08-12", "SalesOrderStatus": "已审批"},
                    {"rid": "so-1", "DeliveryDate": "2026-08-13", "SalesOrderStatus": "已审批"},
                    {"rid": "so-2", "DeliveryDate": "2026-08-13", "SalesOrderStatus": "已审批"},
                    {"rid": "so-void", "DeliveryDate": "2026-08-11", "SalesOrderStatus": "已作废"},
                ]
            },
            {
                ("SalesOrders", "so-fully-shipped"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-fully-shipped",
                    [{"UnShippingQty": 0, "ShipingState": "是", "Unit": "PCS"}],
                ),
                ("SalesOrders", "so-1"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-1",
                    [
                        {"UnShippingQty": 3, "ShipingState": "否", "Unit": "pcs"},
                        {"UnShippingQty": 0, "ShipingState": "否", "Unit": "PCS"},
                    ],
                ),
                ("SalesOrders", "so-2"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-2",
                    [{"UnShippingQty": 4, "ShipingState": "", "Unit": "PCS"}],
                ),
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("sales_next_delivery", include_today=True),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("2026-08-13", result.answer)
        self.assertIn("2 张销售合同", result.answer)
        self.assertIn("未出数量为 7 PCS", result.answer)
        self.assertEqual(result.facts[2]["value"], "2 条")

    def test_shipment_schedule_uses_expected_date_and_customer_filter(self) -> None:
        module = _module(
            "Shipments",
            generation="ship-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "Shipments": [
                    {
                        "rid": "ship-plan-1",
                        "InvoiceNO": "INV-1",
                        "ShipmentStatus": "待出货",
                        "ShipmentExpected": "2026-08-15",
                        "CustomerShortName": "Action EU",
                    },
                    {
                        "rid": "ship-plan-2",
                        "ShipmentStatus": "待出货",
                        "ShipmentExpected": "2026-08-15",
                        "CustomerShortName": "Other",
                    },
                    {
                        "rid": "ship-done",
                        "ShipmentStatus": "已出货",
                        "ShipmentExpected": "2026-08-15",
                        "CustomerShortName": "Action EU",
                    },
                ]
            },
            {
                ("Shipments", "ship-plan-1"): _detail(
                    "Shipments",
                    "ShipmentsLine",
                    "ship-plan-1",
                    [{"ItemNo": "KC-1", "ShippingQty": 8, "Unit": "PCS"}],
                )
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("shipment_document_schedule", customer="Action", days=7),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("1 张待出运单", result.answer)
        self.assertIn("8 PCS", result.answer)
        self.assertEqual(result.records[0]["document_no"], "INV-1")

    def test_delivery_window_lists_only_open_customer_orders(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {
                        "rid": "so-1",
                        "SalesOrderNo": "SO-1",
                        "DeliveryDate": "2026-08-13",
                        "SalesOrderStatus": "已审批",
                        "CustomerShortName": "Action EU",
                    },
                    {
                        "rid": "so-other",
                        "SalesOrderNo": "SO-2",
                        "DeliveryDate": "2026-08-14",
                        "SalesOrderStatus": "已审批",
                        "CustomerShortName": "Other",
                    },
                ]
            },
            {
                ("SalesOrders", "so-1"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-1",
                    [{"UnShippingQty": 6, "ShipingState": "否", "Unit": "PCS"}],
                )
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("sales_delivery_window", customer="Action", days=7),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("有 1 张合同仍待出", result.answer)
        self.assertEqual(result.records[0]["order_no"], "SO-1")
        self.assertEqual(result.records[0]["unshipped"], "6 PCS")

    def test_sales_order_status_summarizes_all_line_quantities(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {
                        "rid": "so-1",
                        "SalesOrderNo": "SO-1",
                        "SalesOrderStatus": "已审批",
                        "CustomerShortName": "Action",
                        "DeliveryDate": "2026-08-20",
                    }
                ]
            },
            {
                ("SalesOrders", "so-1"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-1",
                    [
                        {
                            "ItemNo": "KC-1",
                            "OrderQty": 10,
                            "ShippingQty": 4,
                            "UnShippingQty": 6,
                            "ShipingState": "否",
                            "Unit": "PCS",
                        },
                        {
                            "ItemNo": "KC-2",
                            "OrderQty": 5,
                            "ShippingQty": 5,
                            "UnShippingQty": 0,
                            "ShipingState": "是",
                            "Unit": "PCS",
                        },
                    ],
                )
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("sales_order_status", order_no="so-1"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("订单数量 15 PCS", result.answer)
        self.assertIn("已出 9 PCS", result.answer)
        self.assertIn("未出 6 PCS", result.answer)
        self.assertEqual(result.record_count, 2)

    def test_customer_open_orders_reports_overdue_at_supplied_now(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {
                        "rid": "so-overdue",
                        "SalesOrderNo": "SO-OLD",
                        "SalesOrderStatus": "已审批",
                        "CustomerShortName": "Action",
                        "DeliveryDate": "2026-08-10",
                    }
                ]
            },
            {
                ("SalesOrders", "so-overdue"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-overdue",
                    [{"UnShippingQty": 2, "ShipingState": "否", "Unit": "PCS"}],
                )
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("customer_open_orders", customer="Action"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertEqual(result.facts[2]["value"], "1 张")
        self.assertIn("2026-08-11", result.warnings[0])

    def test_customer_open_order_products_aggregates_full_customer_scope(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {
                        "rid": "so-1",
                        "SalesOrderNo": "SO-1",
                        "SalesOrderStatus": "已审批",
                        "CustomerShortName": "Sainsbury",
                    },
                    {
                        "rid": "so-2",
                        "SalesOrderNo": "SO-2",
                        "SalesOrderStatus": "待确认",
                        "CustomerShortName": "Sainsbury UK",
                    },
                    {
                        "rid": "so-cancelled",
                        "SalesOrderNo": "SO-X",
                        "SalesOrderStatus": "已取消",
                        "CustomerShortName": "Sainsbury",
                    },
                ]
            },
            {
                ("SalesOrders", "so-1"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-1",
                    [
                        {
                            "ItemNo": "KC-1",
                            "CHNItemName": "饭盒",
                            "UnShippingQty": 6,
                            "ShipingState": "否",
                            "Unit": "PCS",
                        },
                        {
                            "ItemNo": "KC-FULL",
                            "CHNItemName": "已出产品",
                            "UnShippingQty": 0,
                            "ShipingState": "是",
                            "Unit": "PCS",
                        },
                    ],
                ),
                ("SalesOrders", "so-2"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-2",
                    [
                        {
                            "ItemNo": "KC-1",
                            "CHNItemName": "饭盒",
                            "UnShippingQty": 4,
                            "ShipingState": "否",
                            "Unit": "PCS",
                        },
                        {
                            "ItemNo": "KC-2",
                            "ENGItemName": "Lunch bag",
                            "UnShippingQty": 2,
                            "ShipingState": "否",
                            "Unit": "CTNS",
                        },
                    ],
                ),
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("customer_open_order_products", customer="Sainsbury"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertEqual(result.record_count, 2)
        self.assertEqual(result.records[0]["item_no"], "KC-1")
        self.assertEqual(result.records[0]["order_count"], "2 张")
        self.assertEqual(result.records[0]["unshipped"], "10 PCS")
        self.assertEqual(result.facts[2]["value"], "2 张")
        self.assertIn("2 个待出产品", result.answer)
        self.assertIn("2 CTNS；10 PCS", result.answer)

    def test_product_activity_matches_all_groups_and_only_open_lines(self) -> None:
        module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "SalesOrders": [
                    {
                        "rid": "so-match",
                        "SalesOrderNo": "SO-MATCH",
                        "CustomerContractNo": "PO-1",
                        "CustomerShortName": "TARGET 040",
                        "SalesOrderStatus": "待确认",
                        "DeliveryDate": "2026-08-18",
                    },
                    {
                        "rid": "so-plastic",
                        "SalesOrderNo": "SO-PLASTIC",
                        "CustomerContractNo": "PO-2",
                        "CustomerShortName": "TARGET 040",
                        "SalesOrderStatus": "待确认",
                        "DeliveryDate": "2026-09-01",
                    },
                    {
                        "rid": "so-cancelled",
                        "SalesOrderNo": "SO-CANCELLED",
                        "CustomerShortName": "TARGET 040",
                        "SalesOrderStatus": "已取消",
                        "DeliveryDate": "2026-08-20",
                    },
                ]
            },
            {
                ("SalesOrders", "so-match"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-match",
                    [
                        {
                            "ItemNo": "KC-SS-1",
                            "CHNItemName": "不锈钢硅胶饭盒",
                            "ENGItemName": "SS SILICONE BENTO",
                            "OrderQty": 100,
                            "UnShippingQty": 60,
                            "ShipingState": "否",
                            "Unit": "PCS",
                        },
                        {
                            "ItemNo": "KC-SS-FULL",
                            "CHNItemName": "不锈钢饭盒",
                            "OrderQty": 20,
                            "UnShippingQty": 0,
                            "ShipingState": "是",
                            "Unit": "PCS",
                        },
                    ],
                ),
                ("SalesOrders", "so-plastic"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "so-plastic",
                    [
                        {
                            "ItemNo": "KC-PLASTIC",
                            "CHNItemName": "塑料饭盒",
                            "OrderQty": 30,
                            "UnShippingQty": 30,
                            "ShipingState": "否",
                            "Unit": "PCS",
                        }
                    ],
                ),
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent(
                "product_activity",
                search_groups=(
                    ("不锈钢", "stainless steel"),
                    ("饭盒", "餐盒", "bento"),
                ),
                lookback_days=30,
                lookahead_days=60,
            ),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertEqual(result.record_count, 1)
        self.assertEqual(result.records[0]["item_no"], "KC-SS-1")
        self.assertEqual(result.records[0]["customer_po"], "PO-1")
        self.assertEqual(result.facts[1]["value"], "1 个")
        self.assertEqual(result.facts[2]["value"], "1 张")
        self.assertEqual(result.facts[3]["value"], "60 PCS")
        self.assertIn("2026-07-12 至 2026-10-10", result.answer)
        self.assertIn("2 张交期范围内", result.evidence[-1])

    def test_customer_po_contents_lists_active_and_zero_quantity_lines(self) -> None:
        module = _module(
            "PurchasePlans",
            generation="plan-generation",
            activated_at=1_786_400_000,
        )
        sales_module = _module(
            "SalesOrders",
            generation="sales-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module, sales_module],
            {
                "PurchasePlans": [
                    {
                        "rid": "plan-1",
                        "PurchasePlanNo": "OG26933TG336-40",
                        "SalesOrderNo": "OG26933TG336-40",
                        "CustomerContractNo": "2655771",
                        "CustomerShortName": "TARGET 040",
                        "ShippingDate": "2026-10-06",
                        "PurchShippingDate": "2026-09-29",
                        "Remark": "KC#43742738 数量120 取消",
                    }
                ],
                "SalesOrders": [
                    {
                        "rid": "sales-1",
                        "SalesOrderNo": "OG26933TG336-40",
                        "CustomerContractNo": "2655771",
                        "Currency": "USD",
                        "TotalSalesAmount": 150,
                    }
                ]
            },
            {
                ("PurchasePlans", "plan-1"): _detail(
                    "PurchasePlans",
                    "PurchasePlansDelivery",
                    "plan-1",
                    [
                        {
                            "ItemNo": "43742769",
                            "CHNItemName": "午餐包（方形蓝色格子）",
                            "SupplierShortName": "润植东来",
                            "OrderQty": 880,
                            "Unit": "PCS",
                        },
                        {
                            "ItemNo": "43535293",
                            "CHNItemName": "AS 龙头水壶（透明）",
                            "SupplierShortName": "甬亿",
                            "OrderQty": 270,
                            "Unit": "SETS",
                        },
                        {
                            "ItemNo": "43742738",
                            "CHNItemName": "960ml 手提保温瓶",
                            "SupplierShortName": "飞洋",
                            "OrderQty": 0,
                            "Unit": "PCS",
                        },
                    ],
                ),
                ("SalesOrders", "sales-1"): _detail(
                    "SalesOrders",
                    "SalesOrdersline",
                    "sales-1",
                    [
                        {
                            "ItemNo": "43742769",
                            "OrderQty": 880,
                            "SalesAmount": 100,
                        },
                        {
                            "ItemNo": "43535293",
                            "OrderQty": 270,
                            "SalesAmount": 50,
                        },
                        {
                            "ItemNo": "43742738",
                            "OrderQty": 0,
                            "SalesAmount": 0,
                        },
                    ],
                ),
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("customer_po_contents", order_no="2655771"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("精确匹配到 1 张采购计划", result.answer)
        self.assertIn("当前要出 2 条货品", result.answer)
        self.assertIn("涉及 2 个 Keycode", result.answer)
        self.assertIn("880 PCS；270 SETS", result.answer)
        self.assertIn("销售货值合计 USD 150", result.answer)
        self.assertIn("另有 1 条数量非正数", result.answer)
        self.assertEqual(result.record_count, 3)
        self.assertEqual(result.records[2]["status"], "数量为0（不计当前要出）")
        self.assertIn("数量120 取消", result.warnings[0])
        self.assertEqual(result.facts[5]["value"], "USD 150")
        self.assertIn("3 条 SalesOrdersline.SalesAmount", result.evidence[-1])

    def test_customer_po_typo_returns_candidate_without_reading_detail(self) -> None:
        module = _module(
            "PurchasePlans",
            generation="plan-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "PurchasePlans": [
                    {
                        "rid": "plan-1",
                        "PurchasePlanNo": "OG26933TG336-40",
                        "CustomerContractNo": "2655771",
                        "CustomerShortName": "TARGET 040",
                        "ShippingDate": "2026-10-06",
                    }
                ]
            },
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("customer_po_contents", order_no="265571"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("没有找到客户 PO/客户合同号 265571", result.answer)
        self.assertIn("2655771", result.answer)
        self.assertEqual(result.record_count, 1)
        self.assertEqual(
            result.suggestions,
            ("客户 PO 2655771 里面要出哪些货？",),
        )
        self.assertIn("没有读取候选详情", result.warnings[0])

    def test_purchase_order_status_and_due_use_purchase_detail_lines(self) -> None:
        module = _module(
            "PurchaseOrders",
            generation="purchase-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "PurchaseOrders": [
                    {
                        "rid": "po-1",
                        "PurchaseOrderNo": "PO-1",
                        "PurchaseOrderStatus": "已审批",
                        "SupplierShortName": "Factory A",
                        "ShippingDate": "2026-08-12",
                    }
                ]
            },
            {
                ("PurchaseOrders", "po-1"): _detail(
                    "PurchaseOrders",
                    "PurchaseOrdersLine",
                    "po-1",
                    [
                        {
                            "ItemNo": "KC-1",
                            "PromiseDate": "2026-08-13",
                            "OrderQty": 10,
                            "ShippingQty": 3,
                            "UnShippingQty": 7,
                            "Unit": "PCS",
                        }
                    ],
                )
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        status = service.answer(
            QueryIntent("purchase_order_status", order_no="PO-1"),
            now=datetime(2026, 8, 11, 9, 0),
        )
        due = service.answer(
            QueryIntent("purchase_due", supplier="Factory A"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("未交 7 PCS", status.answer)
        self.assertEqual(status.records[0]["delivery"], "2026-08-13")
        self.assertIn("2026-08-12", due.answer)
        self.assertIn("1 张采购合同", due.answer)

    def test_purchase_overdue_excludes_fully_received_contracts(self) -> None:
        module = _module(
            "PurchaseOrders",
            generation="purchase-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "PurchaseOrders": [
                    {
                        "rid": "po-open",
                        "PurchaseOrderNo": "PO-OPEN",
                        "PurchaseOrderStatus": "已审批",
                        "SupplierShortName": "Factory A",
                        "ShippingDate": "2026-08-01",
                    },
                    {
                        "rid": "po-done",
                        "PurchaseOrderNo": "PO-DONE",
                        "PurchaseOrderStatus": "已审批",
                        "SupplierShortName": "Factory A",
                        "ShippingDate": "2026-08-02",
                    },
                ]
            },
            {
                ("PurchaseOrders", "po-open"): _detail(
                    "PurchaseOrders",
                    "PurchaseOrdersLine",
                    "po-open",
                    [{"UnShippingQty": 4, "Unit": "PCS"}],
                ),
                ("PurchaseOrders", "po-done"): _detail(
                    "PurchaseOrders",
                    "PurchaseOrdersLine",
                    "po-done",
                    [{"UnShippingQty": 0, "Unit": "PCS"}],
                ),
            },
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("purchase_overdue", supplier="Factory A"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("有 1 张已过合同交期", result.answer)
        self.assertEqual(result.records[0]["order_no"], "PO-OPEN")
        self.assertEqual(result.facts[2]["value"], "10 天")

    def test_stock_lookup_sums_qty_by_warehouse(self) -> None:
        module = _module(
            "Stock",
            generation="stock-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {
                "Stock": [
                    {"rid": "1", "sid": "a", "ItemNo": "KC-1", "Warehouse": "A", "QTY": 10},
                    {"rid": "1", "sid": "b", "ItemNo": "KC-1", "Warehouse": "A", "QTY": -2},
                    {"rid": "2", "sid": "a", "ItemNo": "kc-1", "Warehouse": "B", "QTY": 3},
                    {"rid": "3", "sid": "a", "ItemNo": "OTHER", "Warehouse": "A", "QTY": 99},
                ]
            },
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("stock_lookup", keycode="KC-1"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("合计为 11", result.answer)
        self.assertEqual(result.record_count, 2)
        self.assertEqual(result.records[0], {"warehouse": "A", "quantity": "8"})

    def test_stock_lookup_without_rows_does_not_claim_zero_stock(self) -> None:
        module = _module(
            "Stock",
            generation="stock-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader([module], {"Stock": []}, {})
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        result = service.answer(
            QueryIntent("stock_lookup", keycode="KC-MISSING"),
            now=datetime(2026, 8, 11, 9, 0),
        )

        self.assertIn("无法确定当前库存", result.answer)
        self.assertIn("不能解释为库存为 0", result.answer)
        self.assertEqual(result.facts[1]["value"], "无法确定")
        self.assertEqual(result.record_count, 0)

    def test_missing_detail_fails_closed_instead_of_returning_zero(self) -> None:
        module = _module(
            "Shipments",
            generation="ship-generation",
            activated_at=1_786_400_000,
        )
        reader = _FakeReader(
            [module],
            {"Shipments": [{"rid": "ship-1", "ShipmentStatus": "已出货"}]},
            {},
        )
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "尚未完整发布"):
            service.answer(
                QueryIntent("shipment_document_history", "KC-001"),
                now=datetime(2026, 8, 11, 9, 0),
            )

    def test_query_scope_limit_stops_before_reading_thousands_of_details(self) -> None:
        module = _module(
            "Shipments",
            generation="ship-generation",
            activated_at=1_786_400_000,
        )
        rows = [
            {
                "rid": f"ship-{index}",
                "ShipmentStatus": "待出货",
                "ShipmentExpected": "2026-08-12",
            }
            for index in range(2_001)
        ]
        reader = _FakeReader([module], {"Shipments": rows}, {})
        service = ChangxiangAIQueryService(
            Path("/unused"), reader_factory=lambda _state_dir: reader
        )

        with self.assertRaisesRegex(ChangxiangAIQueryError, "2,000"):
            service.answer(
                QueryIntent("shipment_document_schedule", days=7),
                now=datetime(2026, 8, 11, 9, 0),
            )


class ChangxiangAIQueryRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.conversation_db_path = ensure_store(
            Path(self._temporary_directory.name) / "conversations.db"
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def _delete_test_app(self, *, current_user_id: int = 1) -> Flask:
        root = Path(__file__).resolve().parents[1]
        app = Flask(__name__, template_folder=str(root / "templates"))
        for endpoint in (
            "index",
            "account_workbench",
            "account_history",
            "account_password",
            "admin_users",
            "login",
            "logout",
            "favicon",
            "changxiang_mirror_home",
        ):
            app.add_url_rule(
                f"/_test/delete/{endpoint}",
                endpoint=endpoint,
                view_func=lambda: "stub",
            )

        class _OverviewOnlyService:
            def overview(self):
                return {
                    "ready": True,
                    "reason": "",
                    "cutoff_label": "2026-08-14 09:00:00",
                }

        register_changxiang_ai_query_routes(
            app,
            ChangxiangAIQueryRouteDeps(
                state_dir=Path("/unused"),
                require_feature_access=lambda _feature, _target: None,
                request_next_target=lambda: "/ai-query",
                base_template_context=lambda _scripts: {},
                script_directory=lambda: {},
                csrf_token=lambda: "delete-token",
                assistant_ready_status=lambda: (True, ""),
                assistant_api_key=lambda: "key",
                assistant_base_url=lambda: "",
                assistant_model=lambda: "deepseek-v4-pro",
                assistant_provider_name=lambda: "DeepSeek",
                now_provider=lambda: datetime(2026, 8, 14, 9, 0),
                conversation_db_path=self.conversation_db_path,
                current_user_id=lambda: current_user_id,
                service_factory=lambda _state_dir: _OverviewOnlyService(),
            ),
        )
        return app

    def test_conversation_store_deletes_only_owner_and_cascades_messages(self) -> None:
        store = ConversationStore(self.conversation_db_path)
        conversation_id = store.start_turn(
            user_id=1,
            conversation_id="",
            question="待删除测试对话",
            now=datetime(2026, 8, 14, 9, 0),
        )
        store.append_assistant(
            user_id=1,
            conversation_id=conversation_id,
            content="这是测试回答。",
            now=datetime(2026, 8, 14, 9, 1),
        )

        self.assertFalse(
            store.delete_conversation(user_id=2, conversation_id=conversation_id)
        )
        self.assertIsNotNone(
            store.get_conversation(user_id=1, conversation_id=conversation_id)
        )
        self.assertTrue(
            store.delete_conversation(user_id=1, conversation_id=conversation_id)
        )
        self.assertIsNone(
            store.get_conversation(user_id=1, conversation_id=conversation_id)
        )
        self.assertEqual(
            store.list_messages(user_id=1, conversation_id=conversation_id),
            (),
        )

    def test_delete_route_requires_csrf_and_explicit_confirmation(self) -> None:
        store = ConversationStore(self.conversation_db_path)
        conversation_id = store.start_turn(
            user_id=1,
            conversation_id="",
            question="安全校验测试",
            now=datetime(2026, 8, 14, 9, 0),
        )
        client = self._delete_test_app().test_client()
        delete_path = f"/ai-query/conversations/{conversation_id}/delete"

        self.assertEqual(client.get(delete_path).status_code, 405)
        bad_csrf = client.post(
            delete_path,
            data={
                "csrf_token": "wrong-token",
                "confirm_delete": "1",
                "next_conversation_id": "",
            },
        )
        self.assertEqual(bad_csrf.status_code, 403)
        missing_confirmation = client.post(
            delete_path,
            data={
                "csrf_token": "delete-token",
                "confirm_delete": "0",
                "next_conversation_id": "",
            },
        )
        self.assertEqual(missing_confirmation.status_code, 400)
        self.assertIsNotNone(
            store.get_conversation(user_id=1, conversation_id=conversation_id)
        )

    def test_delete_route_removes_active_conversation_and_returns_landing(self) -> None:
        store = ConversationStore(self.conversation_db_path)
        conversation_id = store.start_turn(
            user_id=1,
            conversation_id="",
            question="删除当前对话测试",
            now=datetime(2026, 8, 14, 9, 0),
        )
        client = self._delete_test_app().test_client()

        response = client.post(
            f"/ai-query/conversations/{conversation_id}/delete",
            data={
                "csrf_token": "delete-token",
                "confirm_delete": "1",
                "next_conversation_id": "",
            },
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Location"], "/ai-query")
        self.assertIsNone(
            store.get_conversation(user_id=1, conversation_id=conversation_id)
        )
        landing = client.get(response.headers["Location"])
        self.assertIn(
            'data-cx-ai-view="landing"',
            landing.get_data(as_text=True),
        )

    def test_delete_route_preserves_other_active_conversation(self) -> None:
        store = ConversationStore(self.conversation_db_path)
        delete_id = store.start_turn(
            user_id=1,
            conversation_id="",
            question="删除侧栏其他对话",
            now=datetime(2026, 8, 14, 9, 0),
        )
        active_id = store.start_turn(
            user_id=1,
            conversation_id="",
            question="继续保留当前对话",
            now=datetime(2026, 8, 14, 9, 1),
        )
        client = self._delete_test_app().test_client()

        response = client.post(
            f"/ai-query/conversations/{delete_id}/delete",
            data={
                "csrf_token": "delete-token",
                "confirm_delete": "1",
                "next_conversation_id": active_id,
            },
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["Location"],
            f"/ai-query?conversation={active_id}",
        )
        self.assertIsNone(store.get_conversation(user_id=1, conversation_id=delete_id))
        self.assertIsNotNone(store.get_conversation(user_id=1, conversation_id=active_id))

    def test_delete_route_cannot_remove_another_accounts_conversation(self) -> None:
        store = ConversationStore(self.conversation_db_path)
        conversation_id = store.start_turn(
            user_id=1,
            conversation_id="",
            question="账号一的对话",
            now=datetime(2026, 8, 14, 9, 0),
        )
        client = self._delete_test_app(current_user_id=2).test_client()

        response = client.post(
            f"/ai-query/conversations/{conversation_id}/delete",
            data={
                "csrf_token": "delete-token",
                "confirm_delete": "1",
                "next_conversation_id": "",
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assertIsNotNone(
            store.get_conversation(user_id=1, conversation_id=conversation_id)
        )

    def test_standalone_route_renders_and_posts_back_to_itself(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = Flask(__name__, template_folder=str(root / "templates"))
        for endpoint in (
            "index",
            "account_workbench",
            "account_history",
            "account_password",
            "admin_users",
            "login",
            "logout",
            "favicon",
            "changxiang_mirror_home",
        ):
            app.add_url_rule(
                f"/_test/{endpoint}",
                endpoint=endpoint,
                view_func=lambda: "stub",
            )

        class _OverviewOnlyService:
            def overview(self):
                return {
                    "ready": True,
                    "reason": "",
                    "cutoff_label": "2026-08-11 09:00:00",
                    "supported_query_count": 45,
                }

        register_changxiang_ai_query_routes(
            app,
            ChangxiangAIQueryRouteDeps(
                state_dir=Path("/unused"),
                require_feature_access=lambda _feature, _target: None,
                request_next_target=lambda: "/ai-query",
                base_template_context=lambda _scripts: {},
                script_directory=lambda: {},
                csrf_token=lambda: "token",
                assistant_ready_status=lambda: (True, ""),
                assistant_api_key=lambda: "key",
                assistant_base_url=lambda: "",
                assistant_model=lambda: "deepseek-chat",
                assistant_provider_name=lambda: "DeepSeek",
                now_provider=lambda: datetime(2026, 8, 11, 9, 0),
                conversation_db_path=self.conversation_db_path,
                current_user_id=lambda: 1,
                service_factory=lambda _state_dir: _OverviewOnlyService(),
            ),
        )

        response = app.test_client().get("/ai-query")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-cx-ai-view="landing"', body)
        self.assertNotIn('data-cx-ai-view="conversation"', body)
        self.assertIn('action="/ai-query"', body)
        self.assertIn('href="/ai-query?new=1"', body)
        self.assertIn("创建新对话", body)
        self.assertIn("工作台首页", body)
        self.assertNotIn("查看数据镜像", body)
        self.assertIn("45 类 + 通用分析", body)
        self.assertIn("财务与结算", body)
        self.assertIn("质量与样品", body)
        new_chat = app.test_client().get("/ai-query?new=1")
        new_chat_body = new_chat.get_data(as_text=True)
        self.assertEqual(new_chat.status_code, 200)
        self.assertIn('data-cx-ai-view="conversation"', new_chat_body)
        self.assertNotIn('data-cx-ai-view="landing"', new_chat_body)
        self.assertIn("还没有历史对话", new_chat_body)
        self.assertIn(
            {"GET", "HEAD", "OPTIONS", "POST"},
            [rule.methods for rule in app.url_map.iter_rules() if rule.endpoint == "changxiang_ai_query_standalone"],
        )

    def test_successful_post_renders_records_and_follow_up_questions(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = Flask(__name__, template_folder=str(root / "templates"))
        for endpoint in (
            "index",
            "account_workbench",
            "account_history",
            "account_password",
            "admin_users",
            "login",
            "logout",
            "favicon",
            "changxiang_mirror_home",
        ):
            app.add_url_rule(
                f"/_test/{endpoint}",
                endpoint=endpoint,
                view_func=lambda: "stub",
            )

        class _RenderableService:
            def overview(self):
                return {
                    "ready": True,
                    "reason": "",
                    "cutoff_label": "2026-08-11 09:00:00",
                    "supported_query_count": 45,
                }

            def answer(self, _intent, *, now):
                del now
                return QueryAnswer(
                    intent="stock_lookup",
                    category_label="产品与库存",
                    answer="KC-1 当前库存为 8。",
                    facts=({"label": "库存", "value": "8"},),
                    evidence=("按仓库汇总。",),
                    warnings=("没有跨单位换算。",),
                    cutoff_label="2026-08-11 09:00:00",
                    source_generation="generation-1",
                    record_columns=(
                        {"key": "warehouse", "label": "仓库"},
                        {"key": "quantity", "label": "库存 QTY"},
                    ),
                    records=({"warehouse": "A", "quantity": "8"},),
                    record_count=1,
                    suggestions=("KC-1 到现在出了多少次货？",),
                )

        register_changxiang_ai_query_routes(
            app,
            ChangxiangAIQueryRouteDeps(
                state_dir=Path("/unused"),
                require_feature_access=lambda _feature, _target: None,
                request_next_target=lambda: "/changxiang/ai-query",
                base_template_context=lambda _scripts: {},
                script_directory=lambda: {},
                csrf_token=lambda: "token",
                assistant_ready_status=lambda: (True, ""),
                assistant_api_key=lambda: "key",
                assistant_base_url=lambda: "",
                assistant_model=lambda: "deepseek-chat",
                assistant_provider_name=lambda: "DeepSeek",
                now_provider=lambda: datetime(2026, 8, 11, 9, 0),
                conversation_db_path=self.conversation_db_path,
                current_user_id=lambda: 1,
                intent_parser=lambda _question: QueryIntent(
                    "stock_lookup", keycode="KC-1"
                ),
                service_factory=lambda _state_dir: _RenderableService(),
            ),
        )

        client = app.test_client()
        response = client.post(
            "/changxiang/ai-query",
            data={"csrf_token": "token", "conversation_id": "", "question": "KC-1 库存是多少？"},
            follow_redirects=True,
        )

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("关联单据明细", body)
        self.assertIn("KC-1 到现在出了多少次货？", body)
        self.assertIn("产品与库存", body)
        self.assertIn('<div class="cx-ai-user-bubble">KC-1 库存是多少？</div>', body)
        self.assertIn(
            'placeholder="继续追问这段对话…" required></textarea>',
            body,
        )
        self.assertIn('data-cx-ai-view="conversation"', body)
        self.assertIn("问答首页", body)
        self.assertIn(
            'action="/changxiang/ai-query/conversations/',
            body,
        )
        self.assertIn("删除这条对话？", body)
        self.assertIn("永久删除", body)

        landing = client.get("/changxiang/ai-query")
        landing_body = landing.get_data(as_text=True)
        self.assertEqual(landing.status_code, 200)
        self.assertIn('data-cx-ai-view="landing"', landing_body)
        self.assertNotIn('<div class="cx-ai-user-bubble">KC-1 库存是多少？</div>', landing_body)

        conversation_location = response.request.path + "?" + response.request.query_string.decode()
        conversation = client.get(conversation_location)
        conversation_body = conversation.get_data(as_text=True)
        self.assertIn('data-cx-ai-view="conversation"', conversation_body)
        self.assertIn('<div class="cx-ai-user-bubble">KC-1 库存是多少？</div>', conversation_body)

    def test_feature_permission_guard_runs_before_page_or_model(self) -> None:
        app = Flask(__name__)
        parser_calls: list[str] = []
        register_changxiang_ai_query_routes(
            app,
            ChangxiangAIQueryRouteDeps(
                state_dir=Path("/unused"),
                require_feature_access=lambda _feature, _target: ("denied", 403),
                request_next_target=lambda: "/changxiang/ai-query",
                base_template_context=lambda _scripts: {},
                script_directory=lambda: {},
                csrf_token=lambda: "token",
                assistant_ready_status=lambda: (True, ""),
                assistant_api_key=lambda: "key",
                assistant_base_url=lambda: "",
                assistant_model=lambda: "deepseek-chat",
                assistant_provider_name=lambda: "DeepSeek",
                now_provider=lambda: datetime(2026, 8, 11, 9, 0),
                conversation_db_path=self.conversation_db_path,
                current_user_id=lambda: 1,
                intent_parser=lambda question: (
                    parser_calls.append(question)
                    or QueryIntent("sales_next_delivery")
                ),
            ),
        )

        response = app.test_client().post(
            "/changxiang/ai-query",
            data={"csrf_token": "token", "question": "下一个交期？"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_data(as_text=True), "denied")
        self.assertEqual(parser_calls, [])

    def test_csrf_rejection_happens_before_model_parser(self) -> None:
        app = Flask(__name__)
        parser_calls: list[str] = []

        class _OverviewOnlyService:
            def overview(self):
                return {
                    "ready": True,
                    "reason": "",
                    "cutoff_label": "2026-08-11 09:00:00",
                }

        register_changxiang_ai_query_routes(
            app,
            ChangxiangAIQueryRouteDeps(
                state_dir=Path("/unused"),
                require_feature_access=lambda _feature, _target: None,
                request_next_target=lambda: "/changxiang/ai-query",
                base_template_context=lambda _scripts: {},
                script_directory=lambda: {},
                csrf_token=lambda: "expected-token",
                assistant_ready_status=lambda: (True, ""),
                assistant_api_key=lambda: "key",
                assistant_base_url=lambda: "",
                assistant_model=lambda: "deepseek-chat",
                assistant_provider_name=lambda: "DeepSeek",
                now_provider=lambda: datetime(2026, 8, 11, 9, 0),
                conversation_db_path=self.conversation_db_path,
                current_user_id=lambda: 1,
                intent_parser=lambda question: (
                    parser_calls.append(question)
                    or QueryIntent("sales_next_delivery")
                ),
                service_factory=lambda _state_dir: _OverviewOnlyService(),
            ),
        )

        with patch(
            "portal_tools.changxiang_ai_query.routes.render_template",
            return_value="rendered",
        ):
            response = app.test_client().post(
                "/changxiang/ai-query",
                data={"csrf_token": "wrong-token", "conversation_id": "", "question": "下一个交期？"},
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(parser_calls, [])

    def test_follow_up_reuses_account_conversation_context(self) -> None:
        app = Flask(__name__)
        parsed_questions: list[str] = []
        resolver_messages: list[tuple[dict[str, object], ...]] = []

        class _Service:
            def overview(self):
                return {"ready": True, "cutoff_label": "2026-08-12 09:00:00"}

            def answer(self, intent, *, now):
                del intent, now
                return QueryAnswer(
                    intent="customer_open_orders",
                    answer="已重新核验关联订单。",
                    facts=(),
                    evidence=("只读镜像重新计算",),
                    warnings=(),
                    cutoff_label="2026-08-12 09:00:00",
                    source_generation="generation-1",
                )

        class _Resolver:
            last_first_token_ms = 12
            last_total_duration_ms = 18

            def resolve(self, question, *, messages):
                self_question = str(question)
                resolver_messages.append(tuple(messages))
                self.asserted_question = self_question
                return ContextRewrite(
                    "最近 Sainsbury 关联订单出货的产品是什么？",
                    True,
                    "承接上一轮客户和订单范围",
                    0.96,
                )

        register_changxiang_ai_query_routes(
            app,
            ChangxiangAIQueryRouteDeps(
                state_dir=Path("/unused"),
                require_feature_access=lambda _feature, _target: None,
                request_next_target=lambda: "/ai-query",
                base_template_context=lambda _scripts: {},
                script_directory=lambda: {},
                csrf_token=lambda: "token",
                assistant_ready_status=lambda: (True, ""),
                assistant_api_key=lambda: "key",
                assistant_base_url=lambda: "",
                assistant_model=lambda: "deepseek-v4-pro",
                assistant_provider_name=lambda: "DeepSeek",
                now_provider=lambda: datetime(2026, 8, 12, 9, 0),
                conversation_db_path=self.conversation_db_path,
                current_user_id=lambda: 7,
                intent_parser=lambda question: (
                    parsed_questions.append(question)
                    or QueryIntent("customer_open_orders", customer="Sainsbury")
                ),
                service_factory=lambda _state_dir: _Service(),
                context_resolver_factory=lambda **_kwargs: _Resolver(),
            ),
        )

        first = app.test_client().post(
            "/ai-query",
            data={
                "csrf_token": "token",
                "conversation_id": "",
                "question": "最近 Sainsbury 出的订单是什么？",
            },
        )
        conversation_id = first.headers["Location"].split("conversation=", 1)[1]
        second = app.test_client().post(
            "/ai-query",
            data={
                "csrf_token": "token",
                "conversation_id": conversation_id,
                "question": "出货的产品是什么？",
            },
        )

        self.assertEqual(first.status_code, 303)
        self.assertEqual(second.status_code, 303)
        self.assertEqual(
            parsed_questions,
            [
                "最近 Sainsbury 出的订单是什么？",
                "最近 Sainsbury 关联订单出货的产品是什么？",
            ],
        )
        self.assertEqual(len(resolver_messages), 1)
        self.assertEqual(
            [message["role"] for message in resolver_messages[0]],
            ["user", "assistant"],
        )


if __name__ == "__main__":
    unittest.main()
