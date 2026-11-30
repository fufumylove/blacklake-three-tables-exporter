"""Homepage guidance must match the actual entry form and account access."""
from __future__ import annotations

import ast
import copy
import unittest
from pathlib import Path
from types import SimpleNamespace


class AssistantCatalogGuidanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "app.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {"_assistant_catalog_items", "_script_usage_guide", "_script_field_requirement",
                 "_script_output_description", "_script_is_web_tool", "_normalize_search_text", "_search_ngrams"}
        cls.functions = ast.Module(body=[node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names], type_ignores=[])

    def catalog(self, tools, scripts=(), *, guest=False):
        import re
        namespace = {"re": re, "g": SimpleNamespace(auth_user={"guest": guest}),
                     "is_guest_account": lambda user: bool(user["guest"]),
                     "_home_tool_entries": lambda directory: tools,
                     "_script_tool_hidden_from_catalog": lambda script: bool(script.get("hidden"))}
        exec(compile(self.functions, "<isolated-assistant-catalog>", "exec"), namespace)
        return namespace["_assistant_catalog_items"]({"entries": list(scripts)})

    def script(self, **changes):
        script = {"id": "bom", "name": "BOM转换", "filename": "BOM转换.py", "folder": "研发",
                  "note": "转换工厂模板", "status": "网页运行", "status_key": "ready",
                  "department_name": "研发", "adapter": {"kind": "dialog_auto", "runnable": True,
                  "mode_label": "网页运行", "action_label": "生成金蝶物料表", "summary": "转换BOM",
                  "fields": [{"name": "bom_file", "label": "工厂模板", "kind": "file", "required": True},
                             {"name": "packaging", "label": "包装资料", "kind": "files", "required": False}]}}
        script.update(changes)
        return script

    def tool(self, **changes):
        tool = {"name": "BOM转换", "status": "已上线", "summary": "转换BOM",
                "route": "/script-tools/bom", "script_id": "bom"}
        tool.update(changes)
        return tool

    def test_web_script_uses_real_form_fields_button_and_outputs(self):
        items = self.catalog([self.tool()], [self.script()])
        self.assertEqual(len(items), 1)
        usage = items[0]["usage"]
        self.assertEqual(usage["inputs"], ["工厂模板：上传 1 个文件，必填。", "包装资料：可一次上传多个文件，可选。"])
        self.assertIn("填写后点击“生成金蝶物料表”。", usage["steps"])
        self.assertTrue(any("zip" in line for line in usage["outputs"]))
        self.assertEqual(items[0]["route"], "/script-tools/bom")

    def test_official_tool_retains_its_published_guide(self):
        usage = {"inputs": ["上传PDF"], "steps": ["点击汇总"], "outputs": ["下载Excel"], "notes": []}
        tool = self.tool(script_id="", usage=usage)
        before = copy.deepcopy(tool)
        self.assertEqual(self.catalog([tool])[0]["usage"], usage)
        self.assertEqual(tool, before)

    def test_upload_formats_come_from_actual_form_and_keep_guide_limits(self):
        script = self.script()
        script['adapter']['fields'][0]['accept'] = '.xlsx,.xls'
        script['adapter']['fields'][1]['accept'] = '.pdf,image/*'
        before = copy.deepcopy(script)
        item = self.catalog([self.tool()], [script])[0]
        self.assertIn('工厂模板允许上传的格式：.xlsx,.xls。', item['usage']['notes'])
        self.assertIn('包装资料允许上传的格式：.pdf,image/*。', item['usage']['notes'])
        self.assertNotIn('csv', str(item['usage']).lower())
        self.assertEqual(script, before)
        locked = self.catalog([self.tool(requires_feature_access=True, has_feature_access=False)], [script])[0]
        self.assertNotIn('.xlsx', str(locked['usage']))

    def test_visible_locked_entry_reports_access_before_operation(self):
        tool = self.tool(requires_feature_access=True, has_feature_access=False, feature_access_label="畅想镜像")
        original = copy.deepcopy(tool)
        item = self.catalog([tool], [self.script()])[0]
        self.assertEqual(item["status_key"], "locked")
        self.assertIn("尚未开通畅想镜像权限", item["status"])
        self.assertIn("联系管理员", item["usage"]["steps"][0])
        self.assertEqual(item["usage"]["inputs"], [])
        self.assertNotIn("生成金蝶物料表", str(item["usage"]))
        self.assertEqual(tool, original)

    def test_authorized_feature_keeps_operational_guide(self):
        item = self.catalog([self.tool(requires_feature_access=True, has_feature_access=True)], [self.script()])[0]
        self.assertEqual(item["status_key"], "ready")
        self.assertIn("生成金蝶物料表", str(item["usage"]))

    def test_non_runnable_script_explains_actual_availability(self):
        script = self.script(status_key="host", status="主机执行", adapter={"kind": "raw_host", "runnable": False,
                              "mode_label": "主机执行", "fields": []})
        item = self.catalog([], [script])[0]
        self.assertEqual(item["status_key"], "host")
        self.assertEqual(item["usage"]["steps"], ["这个入口当前不支持直接运行。"])

    def test_hidden_support_linked_and_guest_scripts_are_not_recommended(self):
        scripts = [self.script(hidden=True, status_key="host"), self.script(id="support", status_key="support"),
                   self.script(id="linked", tool_id="official"), self.script(id="host", status_key="host")]
        self.assertEqual([item["route"] for item in self.catalog([], scripts)], ["/scripts/host"])
        self.assertEqual(self.catalog([], scripts, guest=True), [])


if __name__ == "__main__":
    unittest.main()
