from __future__ import annotations

import copy
import json
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

from flask import Flask

from portal_tools.changxiang_ai_query.access import AuthorizedCatalogReader, access_fingerprint
from portal_tools.changxiang_ai_query.business_policy import PURCHASE_PLAN_POLICY_VERSION
from portal_tools.changxiang_ai_query.general_agent import DeepSeekGeneralQueryAgent
from portal_tools.changxiang_ai_query.routes import ChangxiangAIQueryRouteDeps, register_changxiang_ai_query_routes
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError, QueryAnswer, QueryIntent, _detail_rows
from portal_tools.changxiang_ai_query.store import ConversationStore, ensure_store, present_messages
from portal_tools.q8_data.active_catalog import ActiveModule


def module(table, name=None, fields=("rid",)):
    return ActiveModule(f"{table}::{name or table}", f"generation-{table}", table,
                        name or table, 1, tuple(fields), 1_789_000_000.0)


class Reader:
    def __init__(self):
        self.modules = (
            module("Customers", "客户", ("rid", "CustomerName", "BankAccount", "TaxNo")),
            module("SalesOrders", "销售合同", ("rid", "SalesOrderNo", "TotalAmount")),
            module("Wage", "员工工资", ("rid", "Salary")),
            module("Incomes", "客户收汇", ("rid", "IncomeAmount")),
        )
        self.rows = {"Customers": [{"rid": "C1", "CustomerName": "A", "BankAccount": "private-account", "TaxNo": "private-tax"}]}
        self.calls = []

    def catalog(self):
        return self.modules

    def iter_active_rows(self, *, table_name, module_name, fetch_size=1000):
        self.calls.append(("rows", table_name))
        yield from self.rows.get(table_name, [{"rid": "1"}])

    def read_active_detail_payload(self, source, rid):
        self.calls.append(("detail", source.table_name))
        return {"detail_payload": {"dataset": {"data": {
            "Customers": {"fields": ["rid", "BankAccount", "TaxNo"], "data": self.rows["Customers"]},
            "Wage": {"data": [{"Salary": "secret-pay"}]},
            "Incomes": {"data": [{"IncomeAmount": "secret-income"}]},
        }}, "queries": {"员工工资": {"data": [{"Salary": "secret-pay"}]},
                        "linked": [{"table": "Wage", "data": [{"Salary": "secret-linked-pay"}]}]}}}

    @contextmanager
    def detail_snapshot(self):
        yield self


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.raw = Reader()
        self.reader = AuthorizedCatalogReader("/unused", administrator=False, reader=self.raw)

    def test_catalog_and_model_schema_hide_finance_personnel_and_bank_fields(self):
        modules = self.reader.catalog()
        self.assertEqual({item.table_name for item in modules}, {"Customers", "SalesOrders"})
        schema = DeepSeekGeneralQueryAgent._schema(modules)
        self.assertNotIn("BankAccount", schema)
        self.assertNotIn("TaxNo", schema)
        self.assertNotIn("Wage", schema)
        self.assertNotIn("Incomes", schema)
        self.assertIn("CustomerName", schema)

    def test_rows_redact_confidential_fields_without_mutating_source(self):
        rows = list(self.reader.iter_active_rows(table_name="Customers", module_name="客户"))
        self.assertEqual(rows, [{"rid": "C1", "CustomerName": "A"}])
        self.assertEqual(self.raw.rows["Customers"][0]["BankAccount"], "private-account")

    def test_nested_detail_and_related_modules_are_projected(self):
        wrapped = self.reader.read_active_detail_payload(self.raw.modules[1], "SO1")
        encoded = json.dumps(wrapped)
        for secret in ("private-account", "private-tax", "secret-pay", "secret-linked-pay", "secret-income", "BankAccount", "TaxNo"):
            self.assertNotIn(secret, encoded)
        self.assertIn("CustomerName", encoded)

    def test_direct_reads_of_denied_modules_fail_before_source_reads(self):
        for source in self.raw.modules[2:]:
            with self.subTest(table=source.table_name):
                with self.assertRaises(ChangxiangAIQueryError) as raised:
                    list(self.reader.iter_active_rows(table_name=source.table_name, module_name=source.module_name))
                self.assertEqual(raised.exception.code, "source_access_denied")
                with self.assertRaises(ChangxiangAIQueryError):
                    self.reader.read_active_detail_payload(source, "1")
        self.assertFalse(self.raw.calls)

    def test_model_cannot_filter_or_select_hidden_fields(self):
        agent = DeepSeekGeneralQueryAgent("/unused", api_key="test", base_url="", model="test")
        payload = {"action": "query", "table": "Customers", "module": "客户", "select": ["BankAccount"], "filters": [], "sort": [], "limit": 10}
        with self.assertRaises(ChangxiangAIQueryError):
            agent._query(self.reader, self.reader.catalog(), payload)
        self.assertFalse(self.raw.calls)

    def test_admin_and_snapshot_permissions_are_explicit_and_cache_distinct(self):
        admin = AuthorizedCatalogReader("/unused", administrator=True, reader=self.raw)
        self.assertEqual(len(admin.catalog()), 4)
        self.assertNotEqual(admin.policy_fingerprint, self.reader.policy_fingerprint)
        with self.reader.detail_snapshot() as snapshot:
            self.assertEqual(snapshot.policy_fingerprint, self.reader.policy_fingerprint)
            self.assertEqual({item.table_name for item in snapshot.catalog()}, {"Customers", "SalesOrders"})
            self.assertNotIn("BankAccount", json.dumps(snapshot.read_active_detail_payload(self.raw.modules[0], "C1")))
        # Truthy non-boolean values are never accepted as authenticated admin facts.
        untrusted = AuthorizedCatalogReader("/unused", administrator="true", reader=self.raw)
        self.assertEqual(untrusted.policy_fingerprint, self.reader.policy_fingerprint)

    def test_projection_checks_parent_and_child_permissions_before_reading(self):
        self.raw.read_active_detail_projection = Mock()
        with self.assertRaises(ChangxiangAIQueryError):
            self.reader.read_active_detail_projection(self.raw.modules[2], "1", "WageLine")
        with self.assertRaises(ChangxiangAIQueryError):
            self.reader.read_active_detail_projection(self.raw.modules[1], "1", "Wage")
        self.raw.read_active_detail_projection.assert_not_called()

    def test_cached_projection_is_reauthorized_in_each_account_and_snapshot(self):
        value = self.raw.read_active_detail_payload(self.raw.modules[0], "C1")
        self.raw.read_active_detail_projection = Mock(return_value=value)
        admin = AuthorizedCatalogReader("/unused", administrator=True, reader=self.raw)
        self.assertIn("private-account", json.dumps(admin.read_active_detail_projection(self.raw.modules[0], "C1", "Contacts")))
        with self.reader.detail_snapshot() as snapshot:
            result = snapshot.read_active_detail_projection(self.raw.modules[0], "C1", "Contacts")
        for secret in ("private-account", "private-tax", "secret-pay", "secret-income"):
            self.assertNotIn(secret, json.dumps(result))
        self.assertIn("private-account", json.dumps(value))

    def test_detail_rows_uses_projection_but_keeps_parent_identity_validation(self):
        source = module("PurchasePlans")
        raw = Mock(spec=["read_active_detail_projection", "read_active_detail_payload"])
        raw.read_active_detail_projection.return_value = {"detail_payload": {
            "module_name": source.module_name, "rid": "P1", "complete": True,
            "dataset": {"data": {
                "PurchasePlans": {"isChild": False, "data": {"rid": "P1"}},
                "PurchasePlansLine": {"isChild": True, "data": [{"rid": "L1", "pid": "WRONG", "OrderQty": "9"}]},
            }},
        }}
        with self.assertRaises(ChangxiangAIQueryError) as raised:
            _detail_rows(raw, source, "P1", "PurchasePlansLine")
        self.assertEqual(raised.exception.code, "source_integrity_failed")
        raw.read_active_detail_payload.assert_not_called()
        raw.read_active_detail_projection.assert_called_once_with(source, "P1", "PurchasePlansLine")


def answer(status="verified"):
    return QueryAnswer(intent="stock_lookup", answer="已完成本次计算", facts=(), evidence=(), warnings=(),
                       cutoff_label="2026-09-14", source_generation="generation-stock", verification_status=status)


class RouteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = ensure_store(Path(self.temp.name) / "conversations.db")
        self.store = ConversationStore(self.path)
        self.now = datetime(2026, 9, 14, 12)
        self.audit = []

    def app(self, *, failure=None, status="verified", administrator=True, general_factory=None):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        for endpoint in ("index", "account_workbench", "account_history", "account_password", "admin_users", "login", "logout", "favicon", "changxiang_mirror_home"):
            app.add_url_rule(f"/_test/{endpoint}", endpoint=endpoint, view_func=lambda: "stub")

        class Service:
            def overview(self):
                return {"ready": True, "reason": "", "cutoff_label": "2026-09-14", "supported_query_count": 45}

            def answer(self, _intent, *, now):
                if failure:
                    raise ChangxiangAIQueryError("无法完成本次核验", code=failure)
                return answer(status)

        def service_factory(_state, *, reader_factory):
            self.injected_reader = reader_factory(_state)
            return Service()

        self.general = general_factory or Mock(side_effect=AssertionError("must not replan data failure"))
        deps = ChangxiangAIQueryRouteDeps(
            state_dir=Path(self.temp.name), require_feature_access=lambda *_: None,
            request_next_target=lambda: "/ai-query", base_template_context=lambda *_: {},
            script_directory=lambda: {}, csrf_token=lambda: "test-csrf",
            assistant_ready_status=lambda: (True, ""), assistant_api_key=lambda: "test-key",
            assistant_base_url=lambda: "", assistant_model=lambda: "test-model",
            assistant_provider_name=lambda: "test", now_provider=lambda: self.now,
            conversation_db_path=self.path, current_user_id=lambda: 1,
            current_user_is_admin=lambda: administrator,
            intent_parser=lambda _: QueryIntent("stock_lookup", keycode="KC1"),
            service_factory=service_factory, general_agent_factory=self.general,
            record_tool_run_event=lambda **event: self.audit.append(event),
        )
        register_changxiang_ai_query_routes(app, deps)
        return app

    def post(self, app):
        return app.test_client().post("/ai-query", data={"csrf_token": "test-csrf", "conversation_id": "", "question": "KC1 库存多少？"}, follow_redirects=True)

    def test_fixed_data_failures_do_not_switch_to_general_queries(self):
        for code in ("source_changed", "source_incomplete", "source_unavailable", "source_ambiguous", "source_integrity_failed", "source_access_denied", "query_scope_too_large", "query_timeout"):
            with self.subTest(code=code):
                response = self.post(self.app(failure=code))
                self.assertEqual(response.status_code, 400)
                self.general.assert_not_called()
                self.assertNotIn("数据库已核验", response.get_data(as_text=True))
                self.assertEqual(self.audit[-1]["status"], "failed")

    def test_only_semantic_route_failures_can_replan(self):
        instance = Mock()
        instance.answer.return_value = answer()
        factory = Mock(return_value=instance)
        response = self.post(self.app(failure="business_route_required", general_factory=factory))
        self.assertEqual(response.status_code, 200)
        factory.assert_called_once()
        self.assertIn("reader_factory", factory.call_args.kwargs)

    def test_new_result_is_versioned_and_authorized(self):
        response = self.post(self.app(administrator=False))
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("已按业务口径计算", body)
        self.assertNotIn("历史口径，请重新查询", body)
        conversation = self.store.list_conversations(user_id=1)[0]
        result = self.store.list_messages(user_id=1, conversation_id=conversation["id"])[-1]["result"]
        self.assertEqual(result["business_policy_version"], PURCHASE_PLAN_POLICY_VERSION)
        self.assertEqual(result["access_policy_fingerprint"], access_fingerprint(False))
        self.assertFalse(self.injected_reader.administrator)

    def test_insufficient_answer_is_not_marked_verified_or_successful(self):
        response = self.post(self.app(status="insufficient"))
        body = response.get_data(as_text=True)
        self.assertIn("证据不足，未形成结论", body)
        self.assertNotIn("已按业务口径计算", body)
        self.assertNotIn("数据库已核验", body)
        self.assertEqual(self.audit[-1]["status"], "failed")
        self.assertEqual(self.audit[-1]["metadata"]["result"], "insufficient")

    def test_old_answer_is_preserved_but_labeled_as_obsolete(self):
        conversation = self.store.start_turn(user_id=1, conversation_id="", question="出了几次货", now=self.now)
        self.store.append_assistant(user_id=1, conversation_id=conversation, content="旧结论为 0 次", result=answer().as_view(), now=self.now)
        before = self.store.list_messages(user_id=1, conversation_id=conversation)
        body = self.app().test_client().get(f"/ai-query?conversation={conversation}").get_data(as_text=True)
        self.assertIn("旧结论为 0 次", body)
        self.assertIn("历史口径，请重新查询", body)
        self.assertNotIn("已按业务口径计算", body)
        self.assertEqual(self.store.list_messages(user_id=1, conversation_id=conversation), before)


class HistoryPermissionTests(unittest.TestCase):
    def test_downgraded_role_cannot_read_previous_admin_answer(self):
        source = [{"role": "assistant", "content": "工资敏感值", "result": {
            "business_policy_version": PURCHASE_PLAN_POLICY_VERSION,
            "access_policy_fingerprint": access_fingerprint(True),
            "verification_status": "verified", "records": [{"secret": "bank-value"}],
        }}]
        unchanged = copy.deepcopy(source)
        displayed = present_messages(source, business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
                                     access_policy_fingerprint=access_fingerprint(False), administrator=False)
        self.assertNotIn("工资敏感值", json.dumps(displayed, ensure_ascii=False))
        self.assertNotIn("bank-value", json.dumps(displayed))
        self.assertTrue(displayed[0]["context_excluded"])
        self.assertEqual(source, unchanged)

    def test_legacy_answer_has_no_current_verification_claim(self):
        source = [{"role": "assistant", "content": "旧答案", "result": answer().as_view()}]
        displayed = present_messages(source, business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
                                     access_policy_fingerprint=access_fingerprint(True), administrator=True)
        self.assertTrue(displayed[0]["result"]["is_legacy_policy"])
        self.assertEqual(displayed[0]["result"]["verification_label"], "历史口径，请重新查询")


if __name__ == "__main__":
    unittest.main()
