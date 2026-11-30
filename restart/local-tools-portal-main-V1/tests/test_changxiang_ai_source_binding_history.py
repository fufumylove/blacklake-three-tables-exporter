"""Old generic answers stay readable history, never fresh source evidence."""

import json
import sqlite3
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from portal_tools.changxiang_ai_query.access import access_fingerprint
from portal_tools.changxiang_ai_query.business_policy import (
    GENERAL_SOURCE_BINDING_VERSION,
    PURCHASE_PLAN_POLICY_VERSION,
)
from portal_tools.changxiang_ai_query.context import _compact_context
from portal_tools.changxiang_ai_query.store import (
    ConversationStore,
    SOURCE_BINDING_HISTORY_NOTICE,
    ensure_store,
    present_messages,
)


NOW = datetime(2026, 9, 30, 16, tzinfo=ZoneInfo("Asia/Shanghai"))


def result(*, generic=True, marker=None, admin=False, identifier="98765432"):
    value = {
        "intent": "general_database_agent" if generic else "plan_product_ranking",
        "answer": f"记录 {identifier} 的数量为 87654 PCS。",
        "facts": [{"label": "数量", "value": "87654", "unit": "PCS"}],
        "records": [{"keycode": identifier, "quantity": "87654", "unit": "PCS"}],
        "record_columns": [{"key": "keycode", "label": "Keycode"}],
        "record_count": 1,
        "warnings": ["按现有镜像核对"],
        "verification_status": "verified",
        "business_policy_version": PURCHASE_PLAN_POLICY_VERSION,
        "access_policy_fingerprint": access_fingerprint(admin),
        "resolved_question": "列出相关产品的数量",
    }
    if marker is not None:
        value["source_binding_version"] = marker
    return value


def history(value):
    return [{"role": "user", "content": "列出相关产品的数量"},
            {"role": "assistant", "content": value["answer"], "result": value}]


def present(messages, *, admin=False):
    return present_messages(messages, business_policy_version=PURCHASE_PLAN_POLICY_VERSION,
                            access_policy_fingerprint=access_fingerprint(admin), administrator=admin)


def section(value, *, title="来源明细"):
    return {"id": title, "title": title, "question": value["resolved_question"],
            "status": value["verification_status"], "error_code": "", "result": value}


class SourceBindingHistoryTests(unittest.TestCase):
    def test_old_generic_missing_or_wrong_marker_is_historical_for_both_roles(self):
        for admin in (False, True):
            for marker in (None, "", "source-fields-old"):
                with self.subTest(admin=admin, marker=marker):
                    messages = history(result(marker=marker, admin=admin))
                    before = deepcopy(messages)
                    viewed = present(messages, admin=admin)[-1]
                    self.assertEqual(messages, before)
                    self.assertEqual(viewed["content"], messages[-1]["content"])
                    self.assertEqual(viewed["result"]["records"], messages[-1]["result"]["records"])
                    self.assertEqual(viewed["result"]["verification_status"], "insufficient")
                    self.assertEqual(viewed["result"]["verification_label"], "历史来源未核验，请重新查询")
                    self.assertIn(SOURCE_BINDING_HISTORY_NOTICE, viewed["result"]["history_notice"])
                    self.assertTrue(viewed["context_excluded"])
                    self.assertTrue(viewed["result"]["context_excluded"])
                    self.assertFalse(viewed["result"]["is_legacy_policy"])
                    self.assertNotIn("98765432", _compact_context(present(messages, admin=admin)))
                    self.assertNotIn("87654", _compact_context(present(messages, admin=admin)))

    def test_new_generic_marker_and_fixed_purchase_plan_reports_remain_current(self):
        for generic in (False, True):
            with self.subTest(generic=generic):
                messages = history(result(generic=generic, marker=GENERAL_SOURCE_BINDING_VERSION if generic else None))
                viewed = present(messages)[-1]
                self.assertEqual(viewed["result"]["verification_status"], "verified")
                self.assertEqual(viewed["result"]["verification_label"], "已按业务口径计算")
                self.assertFalse(viewed.get("context_excluded"))
                self.assertFalse(viewed["result"].get("is_legacy_source_binding"))
                self.assertEqual(viewed["result"]["history_notice"], "")
                self.assertIn("98765432", _compact_context(present(messages)))

    def test_existing_purchase_plan_history_notice_is_preserved(self):
        for generic in (False, True):
            with self.subTest(generic=generic):
                old = result(generic=generic)
                old["business_policy_version"] = "retired-policy"
                viewed = present(history(old))[-1]["result"]
                self.assertTrue(viewed["is_legacy_policy"])
                self.assertIn("采购计划交货日期", viewed["history_notice"])
                self.assertEqual(bool(viewed.get("is_legacy_source_binding")), generic)
                self.assertEqual(viewed["verification_label"], "历史来源未核验，请重新查询" if generic else "历史口径，请重新查询")
                self.assertNotIn("98765432", _compact_context(present(history(old))))

    def test_nested_old_generic_excludes_parent_summary_but_keeps_valid_sibling_visible(self):
        parent = result(generic=False, identifier="11111111")
        parent.update(intent="compound_business_report", answer="旧分项 98765432 数量为 87654。",
                      report_sections=[section(result()), section(result(generic=False, identifier="22222222"), title="采购计划")])
        messages = history(parent)
        before = deepcopy(messages)
        viewed = present(messages)[-1]
        self.assertEqual(messages, before)
        self.assertTrue(viewed["context_excluded"])
        self.assertEqual(viewed["result"]["verification_status"], "partial")
        old, current = viewed["result"]["report_sections"]
        self.assertEqual(old["status"], "insufficient")
        self.assertTrue(old["result"]["context_excluded"])
        self.assertIn(SOURCE_BINDING_HISTORY_NOTICE, old["result"]["visible_warnings"])
        self.assertEqual(current["status"], "verified")
        self.assertEqual(current["result"]["records"][0]["keycode"], "22222222")
        self.assertFalse(current["result"].get("context_excluded"))
        self.assertNotIn("98765432", _compact_context(present(messages)))
        self.assertNotIn("87654", _compact_context(present(messages)))

    def test_new_generic_sections_keep_verification_and_context(self):
        for generic_parent in (False, True):
            with self.subTest(generic_parent=generic_parent):
                parent = result(generic=generic_parent, marker=GENERAL_SOURCE_BINDING_VERSION)
                parent["report_sections"] = [section(result(marker=GENERAL_SOURCE_BINDING_VERSION))]
                viewed = present(history(parent))[-1]
                self.assertEqual(viewed["result"]["verification_status"], "verified")
                self.assertEqual(viewed["result"]["report_sections"][0]["status"], "verified")
                self.assertFalse(viewed.get("context_excluded"))
                self.assertIn("98765432", _compact_context(present(history(parent))))

    def test_role_filter_precedes_source_annotation_for_root_and_child(self):
        old_admin = result(admin=True)
        old_admin["answer"] = "PRIVATE_ROOT 98765432"
        viewed = present(history(old_admin))[-1]
        self.assertIsNone(viewed["result"])
        self.assertNotIn("PRIVATE_ROOT", json.dumps(viewed, ensure_ascii=False))
        self.assertNotIn("98765432", json.dumps(viewed, ensure_ascii=False))
        self.assertTrue(viewed["context_excluded"])
        parent = result(generic=False, identifier="11111111")
        parent["report_sections"] = [section(old_admin, title="PRIVATE_TITLE 98765432")]
        encoded = json.dumps(present(history(parent)), ensure_ascii=False)
        for secret in ("PRIVATE_ROOT", "PRIVATE_TITLE", "98765432"):
            self.assertNotIn(secret, encoded)

    def test_rendering_never_rewrites_persisted_answers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = ensure_store(Path(directory) / "history.sqlite3")
            store = ConversationStore(path)
            identifier = store.start_turn(user_id=1, conversation_id="", question="列出相关产品的数量", now=NOW)
            old = result()
            store.append_assistant(user_id=1, conversation_id=identifier, content=old["answer"], result=old, now=NOW)
            messages = store.list_messages(user_id=1, conversation_id=identifier)
            with sqlite3.connect(path) as connection:
                persisted = connection.execute("SELECT content, result_json FROM messages ORDER BY id").fetchall()
            viewed = present(messages)
            self.assertEqual(viewed[-1]["result"]["verification_status"], "insufficient")
            self.assertEqual(store.list_messages(user_id=1, conversation_id=identifier), messages)
            with sqlite3.connect(path) as connection:
                self.assertEqual(connection.execute("SELECT content, result_json FROM messages ORDER BY id").fetchall(), persisted)
            self.assertEqual(json.loads(persisted[-1][1]), old)

    def test_direct_context_rejects_unmarked_generic_without_presentation(self):
        for marker in (None, "", "source-fields-old"):
            with self.subTest(marker=marker):
                encoded = _compact_context(history(result(marker=marker)))
                self.assertNotIn("98765432", encoded)
                self.assertNotIn("87654", encoded)
                self.assertIn("列出相关产品的数量", encoded)
        self.assertIn("98765432", _compact_context(history(result(marker=GENERAL_SOURCE_BINDING_VERSION))))

    def test_direct_context_rejects_parent_summary_with_unmarked_generic_child(self):
        parent = result(generic=False, identifier="11111111")
        parent.update(intent="compound_business_report", answer="旧分项 98765432 数量为 87654。",
                      report_sections=[section(result())])
        encoded = _compact_context(history(parent))
        self.assertNotIn("98765432", encoded)
        self.assertNotIn("87654", encoded)


if __name__ == "__main__":
    unittest.main()
