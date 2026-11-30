from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from flask import Flask, flash, redirect

from portal_tools.tool_feedback import register_tool_feedback
from tests import test_baseline as baseline
from tests.test_bts_mark import ROW, order_bytes


XHR = {"X-Requested-With": "download-progress"}


class FeedbackIsolationTest(unittest.TestCase):
    def test_new_messages_only_and_native_redirect_unchanged(self):
        app = Flask(__name__)
        app.secret_key = "feedback-test-only"
        register_tool_feedback(app)

        @app.post("/run")
        def run():
            flash("缺少供应商简称。")
            flash("第 8 行数量为空。")
            return redirect("/")

        client = app.test_client()
        with client.session_transaction() as session:
            session["_flashes"] = [("message", "旧页面提示")]
        result = client.post("/run", headers=XHR)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json["error"], "缺少供应商简称。\n第 8 行数量为空。")
        self.assertNotIn("Content-Disposition", result.headers)
        with client.session_transaction() as session:
            self.assertEqual(session["_flashes"], [("message", "旧页面提示")])
        self.assertEqual(client.post("/run").status_code, 302)


class ToolFeedbackWebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.portal = baseline.portal_app
        cls.user = baseline.create_user(cls.portal.AUTH_DB_PATH, username="feedback_admin", password="feedback-test-password", role="admin")
        cls.guest = baseline.create_user(cls.portal.AUTH_DB_PATH, username="feedback_guest", password="feedback-test-password",
            account_type="guest", expires_at=time.time() + 3600, allowed_tool_keys=[cls.portal._official_catalog_key("bts_mark")])

    def setUp(self):
        self.client = self.portal.app.test_client()
        with self.client.session_transaction() as session:
            session[self.portal.AUTH_SESSION_USER_ID_KEY] = self.user["id"]
            session[self.portal.AUTH_SESSION_LOGIN_AT_KEY] = time.time()

    def test_bts_no_match_returns_actual_reason_without_page_or_file(self):
        row = list(ROW)
        row[-1] = "普通订单"
        response = self.client.post("/run/mark-tools/bts", headers=XHR,
            data={"source_file": (io.BytesIO(order_bytes([row])), "orders.xlsx")})
        self.assertEqual(response.status_code, 400)
        self.assertIn("备注列中没有找到包含 BTS 的有效数据行", response.json["error"])
        self.assertNotIn("Content-Disposition", response.headers)
        self.assertNotIn("<html", response.get_data(as_text=True))
        retry = self.client.post("/run/mark-tools/bts", headers=XHR,
            data={"source_file": (io.BytesIO(order_bytes()), "orders.xlsx")})
        self.assertEqual(retry.status_code, 200)
        self.assertIn("attachment", retry.headers["Content-Disposition"])

    def test_file_tool_validation_reaches_progress_client(self):
        paths = ["/run/customs", "/run/domestic", "/run/pdf-to-excel", "/run/excel-header-merge",
                 "/run/paper-grid-transfer", "/run/formula-simplifier", "/run/inspection-update-check",
                 "/run/purchase-remark-names", "/run/mark-tools/bts"]
        for path in paths:
            with self.subTest(path=path):
                response = self.client.post(path, headers=XHR)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json["error"])
                self.assertNotIn("Content-Disposition", response.headers)

    def test_script_dialog_and_traceback_produce_business_summary(self):
        manifest = {"ok": False, "messages": [{"kind": "error", "message": "第 15 行物料编码 C00059 不在商品列表中。"}],
                    "stderr": "Traceback (most recent call last):\nValueError: secondary", "new_files": []}
        with tempfile.TemporaryDirectory() as tmp, self.portal.app.test_request_context("/run", headers=XHR):
            response = self.portal._build_download_response({"filename": "sample.py"}, Path(tmp), manifest)
        self.assertEqual(response.status_code, 400)
        self.assertIn("C00059", response.json["error"])
        self.assertNotIn("Traceback", response.json["error"])
        self.assertNotIn("Content-Disposition", response.headers)

    def test_script_no_output_is_recorded_as_failed_without_log_download(self):
        from types import SimpleNamespace
        script = {"id": "sample", "name": "示例", "filename": "sample.py", "adapter": {}}
        manifest = {"ok": True, "messages": [], "new_files": []}

        def run(command, **kwargs):
            Path(command[-1]).write_text(json.dumps(manifest))
            return SimpleNamespace(stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp, self.portal.app.test_request_context("/run", headers=XHR), \
                patch.object(self.portal, "_build_script_execution_config", return_value={}), \
                patch.object(self.portal.subprocess, "run", side_effect=run), \
                patch.object(self.portal, "_record_tool_run_event") as record:
            response = self.portal._run_script_entry(script, {}, Path(tmp))
        self.assertEqual(response.status_code, 400)
        self.assertIn("没有产生可下载的文件", response.json["error"])
        self.assertEqual(record.call_args.kwargs["status"], "failed")
        self.assertEqual(record.call_args.kwargs["output_names"], [])

    def test_script_success_zip_contains_outputs_only(self):
        with tempfile.TemporaryDirectory() as tmp, self.portal.app.test_request_context("/run", headers=XHR):
            root = Path(tmp)
            for name in ("a.xlsx", "b.xlsx"):
                (root / name).write_bytes(order_bytes())
            response = self.portal._build_download_response({"filename": "sample.py", "adapter": {}}, root,
                {"ok": True, "messages": [], "new_files": ["a.xlsx", "b.xlsx"]})
            response.direct_passthrough = False
            with ZipFile(io.BytesIO(response.data)) as archive:
                self.assertEqual(archive.namelist(), ["a.xlsx", "b.xlsx"])

    def test_partial_result_shows_all_issues_and_download_remains_owner_protected(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / "one.xlsx", Path(tmp) / "two.xlsx"]
            for path in paths:
                path.write_bytes(order_bytes())
            issues = [f"第 {index} 行缺少客户货号。" for index in range(10, 50)]
            with self.portal.app.test_request_context("/run", headers=XHR):
                from flask import g
                g.auth_user = self.user
                response = self.portal._download_generated_workbooks(paths, issues, "唛头")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["messages"], issues)
            download_url = response.json["download_url"]
            downloaded = self.client.get(download_url)
            self.addCleanup(downloaded.close)
            self.assertEqual(downloaded.status_code, 200)
            with ZipFile(io.BytesIO(downloaded.data)) as archive:
                self.assertEqual(archive.namelist(), ["one.xlsx", "two.xlsx"])
            self.assertEqual(self.portal.app.test_client().get(download_url).status_code, 302)

    def test_guest_partial_download_requires_owner_and_current_tool_permission(self):
        from flask import g
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.xlsx"
            path.write_bytes(order_bytes())
            with self.portal.app.test_request_context("/run/mark-tools/bts", headers=XHR):
                g.auth_user = self.guest
                self.portal._set_audit_context(tool_key="bts_mark", tool_name="BTS唛头", source_kind="official_tool")
                response = self.portal._download_generated_workbooks([path], ["第 3 行缺少客户合同。"], "唛头")
            url = response.json["download_url"]
            with self.client.session_transaction() as session:
                session[self.portal.AUTH_SESSION_USER_ID_KEY] = self.guest["id"]
            downloaded = self.client.get(url)
            self.addCleanup(downloaded.close)
            self.assertEqual(downloaded.status_code, 200)
            revoked = {**self.guest, "allowed_tool_keys": []}
            with patch.object(self.portal, "_load_request_user", return_value=revoked):
                self.assertEqual(self.client.get(url).status_code, 302)
            other = {**self.guest, "id": self.user["id"]}
            with patch.object(self.portal, "_load_request_user", return_value=other):
                self.assertEqual(self.client.get(url).status_code, 302)
            self.assertEqual(self.client.get("/account/generated-files/99999999/download").status_code, 302)

    def test_empty_result_is_failure_and_html_escapes_message(self):
        with self.portal.app.test_request_context("/run"):
            response = self.portal._download_generated_workbooks([], ["<script>alert(1)</script> 缺少数据"], "结果")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("<script>alert(1)</script>", response.get_data(as_text=True))
        self.assertNotIn("Content-Disposition", response.headers)
