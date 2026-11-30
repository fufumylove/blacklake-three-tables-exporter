"""Compound answers remain separate across storage, permissions, UI and context."""
import json
import shutil
import subprocess
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from flask import Flask

from portal_tools.changxiang_ai_query.access import access_fingerprint
from portal_tools.changxiang_ai_query.business_policy import PURCHASE_PLAN_POLICY_VERSION as VERSION
from portal_tools.changxiang_ai_query.context import DeepSeekContextResolver, _compact_context, _ordinal_target, _context_items, _approved_numeric_tokens
from portal_tools.changxiang_ai_query.routes import ChangxiangAIQueryRouteDeps, register_changxiang_ai_query_routes
from portal_tools.changxiang_ai_query.service import ChangxiangAIQueryError, QueryAnswer, QueryIntent
from portal_tools.changxiang_ai_query.store import ConversationStore, ensure_store, present_messages

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 29, 12, tzinfo=ZoneInfo("Asia/Shanghai"))


def child(title="销量榜", status="verified", first="11111111", second="22222222"):
    result = QueryAnswer("plan_product_ranking", title + "的结果", (), ("按采购计划交货日期统计",),
                         ("不同单位分别比较",), "2026-09-24 00:14:17", "plan-v1,sales-v1",
                         record_columns=({"key": "keycode", "label": "Keycode"}, {"key": "rank", "label": "排名"}),
                         records=({"keycode": first, "rank": "1", "unit": "PCS"}, {"keycode": second, "rank": "2", "unit": "PCS"}),
                         record_count=2, query_filters=("客户：Sainsbury",), business_policy_version=VERSION,
                         verification_status=status)
    return {"id": title, "title": title, "question": "今年 Sainsbury 的产品销量排名？", "status": status,
            "error_code": "query_timeout" if status == "error" else "", "result": asdict(result)}


def bundle(*sections, status="verified"):
    return QueryAnswer("compound_business_report", "已分别整理以下结果。", (), (), (), "2026-09-24 00:14:17",
                       "plan-v1,sales-v1", business_policy_version=VERSION, verification_status=status,
                       report_sections=tuple(sections or (child(), child("金额榜", first="33333333", second="44444444"))))


def history(answer=None, *, admin=False):
    result = (answer or bundle()).as_view()
    result.update(access_policy_fingerprint=access_fingerprint(admin), resolved_question="今年的销量榜和金额榜分别是什么？")
    return [{"role": "user", "content": "今年的销量榜和金额榜分别是什么？"},
            {"role": "assistant", "content": result["answer"], "result": result}]


def presented(messages):
    return present_messages(messages, business_policy_version=VERSION,
                            access_policy_fingerprint=access_fingerprint(False), administrator=False)


class CompoundPresentationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.path = ensure_store(Path(temp.name) / "history.sqlite3")
        self.store = ConversationStore(self.path)
        self.answer = bundle()
        self.admin = False
        app = Flask(__name__, template_folder=str(ROOT / "templates"))
        for endpoint in ("index", "account_workbench", "account_history", "account_password", "admin_users", "login", "logout", "favicon", "changxiang_mirror_home"):
            app.add_url_rule("/_test/" + endpoint, endpoint=endpoint, view_func=lambda: "stub")
        outer = self
        class Service:
            def overview(self): return {"ready": True, "reason": "", "cutoff_label": "test", "source_catalog": []}
            def answer(self, intent, *, now): return outer.answer
        deps = ChangxiangAIQueryRouteDeps(
            state_dir=Path(temp.name), require_feature_access=lambda *_: None, request_next_target=lambda: "/ai-query",
            base_template_context=lambda *_: {}, script_directory=lambda: {}, csrf_token=lambda: "csrf",
            assistant_ready_status=lambda: (True, ""), assistant_api_key=lambda: "test", assistant_base_url=lambda: "",
            assistant_model=lambda: "test", assistant_provider_name=lambda: "test", now_provider=lambda: NOW,
            conversation_db_path=self.path, current_user_id=lambda: 1, current_user_is_admin=lambda: self.admin,
            intent_parser=lambda _: QueryIntent("stock_lookup", keycode="KC1"), service_factory=lambda _: Service())
        register_changxiang_ai_query_routes(app, deps)
        self.client = app.test_client()

    def save(self):
        response = self.client.post("/ai-query", data={"csrf_token": "csrf", "conversation_id": "", "question": "今年的销量榜和金额榜分别是什么？"})
        self.assertEqual(response.status_code, 303)
        conversation = self.store.list_conversations(user_id=1)[0]["id"]
        return response.headers["Location"], self.store.list_messages(user_id=1, conversation_id=conversation)

    def test_six_sections_survive_route_storage_reload_without_merging_and_views_are_detached(self):
        self.answer = bundle(*(child(f"结果{index}") for index in range(6)))
        view = self.answer.as_view(); view["report_sections"][0]["result"]["answer"] = "changed"
        self.assertNotEqual(self.answer.report_sections[0]["result"]["answer"], "changed")
        url, messages = self.save()
        result = messages[-1]["result"]
        self.assertEqual(len(result["report_sections"]), 6)
        self.assertEqual(result["records"], [])
        for section in result["report_sections"]:
            self.assertEqual(section["result"]["resolved_question"], section["question"])
            self.assertEqual(section["result"]["access_policy_fingerprint"], access_fingerprint(False))
            self.assertEqual(len(section["result"]["records"]), 2)
        body = self.client.get(url).get_data(as_text=True)
        self.assertEqual(body.count('data-cx-ai-report-section'), 6)
        self.assertEqual(body.count('data-cx-ai-section-table'), 6)
        self.assertIn("本分项口径与依据", body)

    def test_mixed_and_failed_items_are_visible_and_not_labeled_verified(self):
        failed = child("超时项", "error"); failed["result"]["answer"] = "本项未完成，请稍后再试。"
        self.answer = bundle(child(), child("缺价项", "insufficient"), failed, status="partial")
        url, _ = self.save()
        body = self.client.get(url).get_data(as_text=True)
        self.assertIn("部分结果，尚未完整核验", body)
        self.assertIn("3. 超时项", body)
        self.assertIn("本项未完成，请稍后再试。", body)
        self.assertIn("本项查询未完成", body)
        self.assertEqual(body.count('data-cx-ai-section-table'), 2)

    def test_downgrade_hides_all_children_and_old_policy_cannot_enter_context(self):
        self.admin = True
        url, before = self.save()
        self.admin = False
        body = self.client.get(url).get_data(as_text=True)
        for value in ("销量榜的结果", "金额榜的结果", "22222222", "44444444"):
            self.assertNotIn(value, body)
        source = history(); source[-1]["result"]["business_policy_version"] = "old"
        view = presented(source)
        self.assertTrue(all(section["result"]["is_legacy_policy"] for section in view[-1]["result"]["report_sections"]))
        self.assertNotIn("22222222", _compact_context(view))
        self.assertNotIn("44444444", _compact_context(view))
        self.assertEqual(before[-1]["result"]["report_sections"][0]["result"]["answer"], "销量榜的结果")

    def test_malformed_and_cross_role_child_are_redacted_without_breaking_history(self):
        for invalid in ("invalid", [None], [{"result": "invalid"}], [{"result": [1, 2]}]):
            with self.subTest(invalid=invalid):
                source = history(); source[-1]["result"]["report_sections"] = invalid
                view = presented(source)
                self.assertEqual(view[-1]["result"]["verification_status"], "partial")
        source = history()
        section = source[-1]["result"]["report_sections"][0]
        section["result"].update(access_policy_fingerprint=access_fingerprint(True), answer="SENSITIVE_CHILD")
        rendered = json.dumps(presented(source), ensure_ascii=False)
        self.assertNotIn("SENSITIVE_CHILD", rendered)
        self.assertNotIn("22222222", _compact_context(presented(source)))


class CompoundContextTests(unittest.TestCase):
    def test_different_rankings_require_a_section_and_explicit_section_resolves_its_own_object(self):
        items = _context_items(presented(history()))
        with self.assertRaises(ChangxiangAIQueryError) as error:
            _ordinal_target("第二个产品呢", items)
        self.assertEqual(error.exception.code, "context_ambiguous")
        self.assertEqual(_ordinal_target("第一项中第二个产品呢", items), ("keycode", "22222222"))
        self.assertEqual(_ordinal_target("金额榜中第二个产品呢", items), ("keycode", "44444444"))
        with self.assertRaises(ChangxiangAIQueryError):
            _ordinal_target("第三项中第二个产品呢", items)
        with self.assertRaises(ChangxiangAIQueryError):
            _ordinal_target("第一项金额榜中第二个产品呢", items)

    def test_incomplete_old_and_failed_sections_cannot_supply_an_ordinal(self):
        for state in ("error", "insufficient", "partial"):
            source = history(bundle(child("销量榜", state), child("金额榜"), status="partial"))
            with self.subTest(state=state), self.assertRaises(ChangxiangAIQueryError):
                _ordinal_target("第一项中第二个产品呢", _context_items(presented(source)))
        source = history(); source[-1]["result"]["report_sections"][0]["result"]["business_policy_version"] = "old"
        with self.assertRaises(ChangxiangAIQueryError):
            _ordinal_target("第一项中第二个产品呢", _context_items(presented(source)))

    def test_explicit_section_keeps_its_own_period_and_metric(self):
        source = history()
        source[-1]["result"]["report_sections"][1]["question"] = "去年 Sainsbury 的产品销售额排名？"
        messages = presented(source)
        def validate(question):
            return DeepSeekContextResolver._validated_rewrite(
                {"standalone_question": question, "used_context": True, "reason": "选第一项", "confidence": .99},
                current="第一项中第二个产品呢", messages=messages, model_route="test", now=NOW)
        validate("今年 Sainsbury 的 keycode 22222222 销量是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("去年 Sainsbury 的 keycode 22222222 销售额是多少？")
        with self.assertRaises(ChangxiangAIQueryError):
            validate("今年 Sainsbury 的 keycode 22222222 销售额是多少？")

    def test_compound_budget_limits_numeric_evidence_to_visible_records(self):
        source = history()
        for section in source[-1]["result"]["report_sections"]:
            section["result"]["records"] = [{"keycode": str(80000000 + index), "extra": "大字段" * 80} for index in range(30)]
            section["result"]["record_count"] = 30
        with patch("portal_tools.changxiang_ai_query.context.MAX_CONTEXT_CHARS", 1800):
            encoded = _compact_context(presented(source))
            json.loads(encoded)
            approved = _approved_numeric_tokens("第二个产品呢", presented(source), now=NOW)
            self.assertLessEqual(len(encoded), 1800)
            for identifier in {str(80000000 + index) for index in range(30)} & approved:
                self.assertIn(identifier, encoded)
            self.assertNotIn("80000029", approved)


class CompoundCopyTests(unittest.TestCase):
    def test_copy_includes_each_state_answer_boundary_and_table(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
class Element{addEventListener(){}} class HTMLElement extends Element{}
class HTMLTextAreaElement extends HTMLElement{style={};scrollHeight=25;}
class HTMLFormElement extends HTMLElement{querySelector(){return null;}} class HTMLButtonElement extends HTMLElement{}
const question=new HTMLTextAreaElement(),form=new HTMLFormElement(),button=new HTMLButtonElement();
const node=textContent=>({textContent});
function section(title,state,answer,notice,table){return {
 querySelector:s=>node(s==='[data-cx-ai-section-title]'?title:state),
 querySelectorAll:s=>s==='[data-cx-ai-section-copy]'?[node(answer)]:s==='[data-cx-ai-section-table]'?(table?[{rows:[{cells:[node('Keycode'),node('数量')]},{cells:[node('22222222'),node('8')]}]}]:[]):notice?[node(notice)]:[]
};}
const sections=[section('1. 销量榜','已按业务口径计算','第一项答案','分单位比较',true),section('2. 金额榜','本项查询未完成','第二项未完成，请重试。','',false)];
const result={querySelector:s=>node('分别查询结果'),querySelectorAll:s=>s==='[data-cx-ai-report-section]'?sections:[]};
button.closest=s=>s==='[data-cx-ai-result]'?result:s==='[data-cx-ai-copy-answer]'?button:null;
const listeners={};let copied='';
const document={body:{},querySelector:s=>s==='#cx-ai-question'?question:s==='[data-cx-ai-form]'?form:null,querySelectorAll:()=>[],addEventListener:(n,f)=>listeners[n]=f};
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),{document,Element,HTMLElement,HTMLTextAreaElement,HTMLFormElement,HTMLButtonElement,window:{setTimeout(){}},navigator:{clipboard:{writeText:async text=>copied=text}}});
(async()=>{await listeners.click({target:button});for(const expected of ['1. 销量榜','第一项答案','分单位比较','22222222\t8','2. 金额榜','本项查询未完成','第二项未完成，请重试。'])assert.ok(copied.includes(expected),expected);})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        completed = subprocess.run([shutil.which("node"), "-e", script, str(ROOT / "static/changxiang_ai_query.js")],
                                   capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
