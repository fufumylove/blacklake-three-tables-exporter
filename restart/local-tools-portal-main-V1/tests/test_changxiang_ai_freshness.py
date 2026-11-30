from __future__ import annotations

import copy
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import Mock

from flask import Flask

from portal_tools.changxiang_ai_query.freshness import (
    SHANGHAI, answer_freshness, catalog_sources, overview_freshness,
    present_answer_freshness, source_freshness,
)
from portal_tools.changxiang_ai_query.routes import ChangxiangAIQueryRouteDeps, register_changxiang_ai_query_routes
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryService, QueryAnswer, QueryIntent, _cutoff_label
from portal_tools.changxiang_ai_query.store import ConversationStore, ensure_store
from portal_tools.q8_data.active_catalog import ActiveCatalogReadError, ActiveModule


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 29, 12, tzinfo=SHANGHAI)


def module(table="PurchasePlans", name="采购计划", generation="plan-v1", published="2026-09-11T00:14:21+08:00"):
    return ActiveModule(table + "::" + name, generation, table, name, 1, ("rid",), datetime.fromisoformat(published).timestamp())


class FreshnessTests(unittest.TestCase):
    def test_utc_clock_crosses_shanghai_business_date(self):
        sources = catalog_sources([module(published="2026-09-28T15:59:00+00:00")])
        result = source_freshness(sources, now=datetime(2026, 9, 28, 16, 1, tzinfo=timezone.utc))
        self.assertEqual(result["sources"][0]["published_label"], "2026-09-28 23:59:00")
        self.assertEqual(result["age_days"], 1)
        self.assertEqual(result["freshness_status"], "dated")

    def test_naive_application_clock_is_shanghai_not_host_timezone(self):
        source = module(published="2026-09-28T16:01:00+00:00")
        self.assertEqual(_cutoff_label(source.activated_at), "2026-09-29 00:01:00")
        result = source_freshness(catalog_sources([source]), now=datetime(2026, 9, 29, 0, 2))
        self.assertEqual(result["freshness_status"], "today")
        self.assertIn("非实时", result["notice"])

    def test_old_complete_historical_answer_is_not_blocked_or_downgraded(self):
        original = [{"role": "assistant", "content": "2024 年统计已完成", "result": {
            "source_generation": "plan-v1", "verification_status": "verified", "warnings": [],
        }}]
        before = copy.deepcopy(original)
        result = present_answer_freshness(original, catalog_sources([module()]), now=NOW)[0]["result"]
        self.assertEqual(result["verification_status"], "verified")
        self.assertEqual(result["source_freshness"]["age_days"], 18)
        self.assertIn("历史期间仍可", result["source_freshness"]["notice"])
        self.assertEqual(original, before)

    def test_unrelated_older_module_does_not_change_answer_freshness(self):
        sources = catalog_sources([module(), module("Stock", "库存", "stock-v1", "2020-01-01T00:00:00+08:00")])
        result = answer_freshness({"source_generation": "plan-v1"}, sources, now=NOW)
        self.assertEqual(result["age_days"], 18)
        self.assertEqual([source["table_name"] for source in result["sources"]], ["PurchasePlans"])

    def test_each_related_source_retains_its_own_date(self):
        sources = catalog_sources([module(), module("SalesOrders", "销售合同", "sales-v1", "2026-09-29T00:00:00+08:00")])
        result = answer_freshness({"source_generation": "plan-v1,sales-v1"}, sources, now=NOW)
        self.assertEqual([source["age_days"] for source in result["sources"]], [18, 0])

    def test_saved_answer_keeps_its_original_generation_after_publication(self):
        saved = answer_freshness({"source_generation": "plan-v1"}, catalog_sources([module()]), now=NOW)
        current = catalog_sources([module(generation="plan-v2", published="2026-09-29T00:00:00+08:00")])
        displayed = answer_freshness({"source_generation": "plan-v1", "source_freshness": saved}, current,
                                     now=datetime(2026, 9, 30, tzinfo=SHANGHAI))
        self.assertEqual(displayed["age_days"], 19)
        self.assertEqual(displayed["sources"][0]["generation_id"], "plan-v1")

    def test_unknown_old_answer_does_not_borrow_new_source_date_or_parse_text(self):
        result = answer_freshness({"source_generation": "retired", "cutoff_label": "2026-09-29"},
                                  catalog_sources([module()]), now=NOW)
        self.assertEqual(result["freshness_status"], "unknown")
        self.assertEqual(result["sources"], [])
        self.assertIsNone(result["age_days"])

    def test_missing_or_ambiguous_related_sources_are_not_reported_current(self):
        sources = catalog_sources([module(), module("Other", "另一个来源", "plan-v1")])
        for generation in ("plan-v1", "missing", ""):
            with self.subTest(generation=generation):
                result = answer_freshness({"source_generation": generation}, sources, now=NOW)
                self.assertEqual(result["freshness_status"], "unknown")
        self.assertEqual(overview_freshness(catalog_sources([module()]), now=NOW)["freshness_status"], "unknown")

    def test_invalid_and_future_dates_do_not_claim_today(self):
        for timestamp in (float("nan"), float("inf"), 0, True, None, "bad", NOW.timestamp() + 86400):
            with self.subTest(timestamp=timestamp):
                source = dict(catalog_sources([module()])[0], activated_at=timestamp)
                result = source_freshness([source], now=NOW)
                self.assertEqual(result["freshness_status"], "unknown")

    def test_catalog_status_is_not_global_query_gate(self):
        reader = Mock()
        reader.catalog.return_value = (module("Stock", "库存", "stock-v1"),)
        service = ChangxiangAIQueryService("/unused", reader_factory=lambda _: reader)
        result = service.overview(now=NOW)
        self.assertTrue(result["ready"])
        self.assertEqual(result["status_label"], "部分来源可查询")
        self.assertEqual(result["source_freshness"]["freshness_status"], "unknown")
        reader.catalog.side_effect = ActiveCatalogReadError("incomplete current catalog")
        self.assertFalse(service.overview(now=NOW)["ready"])


class NoticeParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.details_depth = 0
        self.notices = []
        self.answer_blocks = []

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            self.details_depth += 1
        if "data-cx-ai-answer-notice" in dict(attrs):
            self.notices.append(self.details_depth)
        block_classes = {"cx-ai-result-meta", "cx-ai-history-notice", "cx-ai-answer",
                         "cx-ai-facts", "cx-ai-answer-source", "cx-ai-records", "cx-ai-answer-warnings"}
        self.answer_blocks.extend(name for name in dict(attrs).get("class", "").split() if name in block_classes)

    def handle_endtag(self, tag):
        if tag == "details":
            self.details_depth -= 1


class FreshnessPageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = ensure_store(Path(temp.name) / "conversations.db")
        self.store = ConversationStore(self.path)
        self.modules = (module(), module("SalesOrders", "销售合同", "sales-v1"))
        self.answer_status = "verified"
        self.now = NOW
        app = Flask(__name__, template_folder=str(ROOT / "templates"))
        for endpoint in ("index", "account_workbench", "account_history", "account_password", "admin_users", "login", "logout", "favicon", "changxiang_mirror_home"):
            app.add_url_rule("/_test/" + endpoint, endpoint=endpoint, view_func=lambda: "stub")

        outer = self
        class Service:
            def overview(self, *, now=None):
                reader = Mock()
                reader.catalog.return_value = outer.modules
                return ChangxiangAIQueryService("/unused", reader_factory=lambda _: reader).overview(now=now)

            def answer(self, intent, *, now):
                return QueryAnswer(intent="stock_lookup", answer="统计得到 6 件",
                                   facts=({"label": "测试数量", "value": "6 件"},), evidence=(),
                                   warnings=("缺少销售单价，不能计算销售额。",), cutoff_label="2026-09-11 00:14:21",
                                   source_generation="plan-v1", verification_status=outer.answer_status)

        deps = ChangxiangAIQueryRouteDeps(
            state_dir=Path(temp.name), require_feature_access=lambda *_: None,
            request_next_target=lambda: "/ai-query", base_template_context=lambda *_: {},
            script_directory=lambda: {}, csrf_token=lambda: "test-csrf", assistant_ready_status=lambda: (True, ""),
            assistant_api_key=lambda: "test", assistant_base_url=lambda: "", assistant_model=lambda: "test",
            assistant_provider_name=lambda: "test", now_provider=lambda: self.now,
            conversation_db_path=self.path, current_user_id=lambda: 1, current_user_is_admin=lambda: True,
            intent_parser=lambda _: QueryIntent("stock_lookup", keycode="KC1"), service_factory=lambda _: Service(),
        )
        register_changxiang_ai_query_routes(app, deps)
        self.client = app.test_client()

    def test_landing_and_conversation_show_non_realtime_local_edit_boundary(self):
        for url in ("/ai-query", "/ai-query?new=1"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            body = response.get_data(as_text=True)
            self.assertIn("Q8 历史导出数据，非实时", body)
            self.assertIn("默认不含工作台本地新增、编辑", body)
            self.assertIn("18 天前发布", body)
            self.assertIn("上海时间", body)
            self.assertNotIn("数据已就绪", body)

    def test_answer_warnings_are_visible_and_saved_generation_does_not_refresh(self):
        response = self.client.post("/ai-query", data={"csrf_token": "test-csrf", "conversation_id": "", "question": "KC1库存多少？"})
        self.assertEqual(response.status_code, 303)
        url = response.headers["Location"]
        conversation = self.store.list_conversations(user_id=1)[0]
        before = self.store.list_messages(user_id=1, conversation_id=conversation["id"])
        self.assertEqual(before[-1]["result"]["source_freshness"]["sources"][0]["generation_id"], "plan-v1")
        self.modules = (module(generation="plan-v2", published="2026-09-29T00:00:00+08:00"),)
        self.now = datetime(2026, 9, 30, 12, tzinfo=SHANGHAI)
        body = self.client.get(url).get_data(as_text=True)
        self.assertIn("19 天前发布", body)
        self.assertIn("已按业务口径计算", body)
        self.assertIn("缺少销售单价，不能计算销售额。", body)
        parser = NoticeParser()
        parser.feed(body)
        self.assertEqual(parser.notices, [0, 0])
        self.assertEqual(parser.answer_blocks, ["cx-ai-result-meta", "cx-ai-answer", "cx-ai-facts",
                                                "cx-ai-answer-source", "cx-ai-records", "cx-ai-answer-warnings"])
        self.assertEqual(self.store.list_messages(user_id=1, conversation_id=conversation["id"]), before)

    def test_insufficient_result_has_prominent_notice(self):
        self.answer_status = "insufficient"
        response = self.client.post("/ai-query", data={"csrf_token": "test-csrf", "conversation_id": "", "question": "KC1库存多少？"}, follow_redirects=True)
        body = response.get_data(as_text=True)
        self.assertIn("证据尚不完整，请留意以下边界", body)
        parser = NoticeParser()
        parser.feed(body)
        self.assertEqual(parser.notices, [0, 0])
        self.assertEqual(parser.answer_blocks, ["cx-ai-result-meta", "cx-ai-answer-warnings", "cx-ai-answer",
                                                "cx-ai-facts", "cx-ai-answer-source", "cx-ai-records"])


class CopyBoundaryTests(unittest.TestCase):
    def test_copy_keeps_only_this_answer_visible_notices(self):
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
class Element { addEventListener() {} }
class HTMLElement extends Element {}
class HTMLTextAreaElement extends HTMLElement { style = {}; scrollHeight = 25; }
class HTMLFormElement extends HTMLElement { querySelector() { return null; } }
class HTMLButtonElement extends HTMLElement {}
const question = new HTMLTextAreaElement();
const form = new HTMLFormElement();
const button = new HTMLButtonElement();
const localNotices = ['历史口径，请重新查询', '采购计划 2026-09-11，18 天前发布', '缺少价格，不能计算金额'];
const result = {
  querySelector(selector) { assert.equal(selector, '.cx-ai-answer'); return {textContent: '统计得到 6 件'}; },
  querySelectorAll(selector) {
    if (selector === '[data-cx-ai-report-section]') return [];
    assert.equal(selector, '.cx-ai-history-notice, [data-cx-ai-answer-notice]');
    return localNotices.map(textContent => ({textContent}));
  }
};
button.closest = selector => selector === '[data-cx-ai-result]' ? result : selector === '[data-cx-ai-copy-answer]' ? button : null;
const listeners = {};
let copied;
const document = {
  body: {}, querySelector: selector => selector === '#cx-ai-question' ? question : selector === '[data-cx-ai-form]' ? form : null,
  querySelectorAll: () => [], addEventListener: (name, callback) => { listeners[name] = callback; }
};
const context = {document, Element, HTMLElement, HTMLTextAreaElement, HTMLFormElement, HTMLButtonElement,
  window: {setTimeout() {}}, navigator: {clipboard: {writeText: async text => {copied = text;}}}};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  await listeners.click({target: button});
  assert.equal(copied, [...localNotices, '统计得到 6 件'].join('\n\n'));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node is required for the answer copy boundary check")
        completed = subprocess.run([node, "-e", script, str(ROOT / "static/changxiang_ai_query.js")],
                                   capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
