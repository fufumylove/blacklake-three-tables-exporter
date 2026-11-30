from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask, g

from portal_tools.salary_reconcile import routes


_MISSING = object()


class SalaryReconcileAccessIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="salary-reconcile-owner-")
        self.state_dir = Path(self.temp.name)
        self.actor: dict[str, object] | None = None
        self.script_id = "salary-script"
        self.script = {
            "id": self.script_id,
            "name": "工资核对",
            "department_id": "finance",
            "department_name": "财务",
            "subsection_id": "",
            "subsection_name": "",
            "note": "工资核对测试脚本",
            "adapter": {
                "summary": "工资核对",
                "fields": [],
                "action_label": "开始运行",
            },
        }
        self.script_directory = {
            "entries": [self.script],
            "groups": [],
            "summary": {"total": 1, "ready": 1, "host": 0, "support": 0},
            "by_id": {self.script_id: self.script},
        }

        self.audit = Mock()
        self.send_archived_file = Mock(
            side_effect=lambda path, **_kwargs: f"archived:{Path(path).name}"
        )
        self.download_generated_workbooks = Mock(return_value="employee-download")
        self.salary_module = Mock()
        self.salary_module_loader = Mock(return_value=self.salary_module)
        self.sheet_merge_module_loader = Mock()
        self.save_uploaded_workbook = Mock(side_effect=self._save_uploaded_workbook)

        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY="salary-reconcile-owner-test-key")
        self.app.add_url_rule("/", endpoint="index", view_func=lambda: "index")
        self.app.add_url_rule(
            "/script-tools/<script_id>",
            endpoint="script_tool_page",
            view_func=lambda script_id: f"script:{script_id}",
        )
        self.app.add_url_rule(
            "/script-tools/<script_id>/run",
            endpoint="run_script_tool",
            view_func=lambda script_id: f"run:{script_id}",
            methods=["POST"],
        )

        @self.app.before_request
        def _load_actor() -> None:
            g.auth_user = dict(self.actor) if self.actor else None

        self.deps = routes.SalaryReconcileRouteDeps(
            script_directory=lambda: self.script_directory,
            is_salary_reconcile_script=lambda script: script.get("id") == self.script_id,
            base_template_context=lambda _directory: {},
            catalog_entry_by_key=lambda _directory, _key: None,
            script_catalog_key=lambda value: f"script:{value}",
            script_tool_tags=lambda _script: ["工资"],
            script_usage_guide=lambda _script, _tool: {},
            set_audit_context=self.audit,
            save_uploaded_workbook=self.save_uploaded_workbook,
            send_archived_file=self.send_archived_file,
            download_generated_workbooks=self.download_generated_workbooks,
            load_salary_reconcile_module=self.salary_module_loader,
            load_salary_sheet_merge_module=self.sheet_merge_module_loader,
            state_dir=self.state_dir,
            session_key="salary_job_id",
        )
        routes.register_salary_reconcile_routes(self.app, self.deps)
        self.client = self.app.test_client()
        self._job_sequence = 0

    def tearDown(self) -> None:
        self.temp.cleanup()

    @staticmethod
    def _internal_user(user_id: int, *, role: str = "user") -> dict[str, object]:
        return {
            "id": user_id,
            "username": f"user-{user_id}",
            "role": role,
            "account_type": "internal",
            "is_active": True,
        }

    @staticmethod
    def _guest_user(user_id: int) -> dict[str, object]:
        return {
            "id": user_id,
            "username": f"guest-{user_id}",
            "role": "user",
            "account_type": "guest",
            "is_active": True,
        }

    @staticmethod
    def _save_uploaded_workbook(upload, directory: Path, label: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        output_path = directory / f"{label}.xlsx"
        upload.save(output_path)
        return output_path

    def _create_cached_job(self, *, owner_user_id: object = _MISSING) -> tuple[str, Path]:
        self._job_sequence += 1
        job_id = f"{self._job_sequence:024x}"
        job_dir = self.state_dir / job_id
        job_dir.mkdir(parents=True)

        process_path = job_dir / "工序文件.xlsx"
        performance_path = job_dir / "绩效工资配置文件.xlsx"
        report_path = job_dir / "生产报表文件.xlsx"
        for source_path in (process_path, performance_path, report_path):
            source_path.write_bytes(b"source")
        routes._salary_reconcile_result_path(job_dir).write_bytes(b"result")

        employee_dir = routes._salary_employee_salary_output_dir(job_dir)
        employee_dir.mkdir(parents=True)
        (employee_dir / "员工甲.xlsx").write_bytes(b"employee")
        routes._save_salary_employee_editor_state(
            job_dir,
            {
                "departments": [
                    {
                        "key": "needle",
                        "label": "针车",
                        "department_name": "针车",
                        "employees": [],
                    }
                ]
            },
        )

        status: dict[str, object] = {
            "job_id": job_id,
            "status": "completed",
            "process_file_path": str(process_path),
            "performance_file_path": str(performance_path),
            "report_file_path": str(report_path),
            "temporary_prices": {},
            "report_unmatched_row_count": 0,
            "employee_salary_ready": True,
        }
        if owner_user_id is not _MISSING:
            status["owner_user_id"] = owner_user_id
        routes._save_salary_reconcile_status(job_dir, status)
        return job_id, job_dir

    def _job_url(self, job_id: str, suffix: str) -> str:
        return f"/script-tools/{self.script_id}/salary-reconcile/jobs/{job_id}{suffix}"

    def test_start_persists_immutable_owner_before_job_processing(self) -> None:
        self.actor = self._internal_user(11)

        def fake_run(_deps, job_id, job_dir, **_kwargs):
            return routes._save_salary_reconcile_status(
                job_dir,
                {"job_id": job_id, "status": "completed", "report_unmatched_row_count": 0},
            )

        with patch.object(routes, "_run_salary_reconcile_job", side_effect=fake_run) as run_job:
            response = self.client.post(
                f"/script-tools/{self.script_id}/salary-reconcile/start",
                data={
                    "process_file": (io.BytesIO(b"process"), "process.xlsx"),
                    "performance_file": (io.BytesIO(b"performance"), "performance.xlsx"),
                    "report_file": (io.BytesIO(b"report"), "report.xlsx"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(run_job.call_count, 1)
        job_dirs = [child for child in self.state_dir.iterdir() if child.is_dir()]
        self.assertEqual(len(job_dirs), 1)
        job_dir = job_dirs[0]
        status = routes._load_salary_reconcile_status(job_dir)
        self.assertEqual(status["owner_user_id"], 11)
        self.assertEqual(status["job_id"], job_dir.name)
        with self.client.session_transaction() as browser_session:
            self.assertEqual(browser_session[self.deps.session_key], job_dir.name)

        with self.assertRaisesRegex(ValueError, "不能转移"):
            routes._save_salary_reconcile_status(job_dir, {"owner_user_id": 12})
        self.assertEqual(
            routes._load_salary_reconcile_status(job_dir)["owner_user_id"],
            11,
        )

    def test_other_user_is_denied_by_every_job_endpoint_before_business_logic(self) -> None:
        job_id, job_dir = self._create_cached_job(owner_user_id=11)
        status_before = routes._salary_reconcile_status_path(job_dir).read_text(encoding="utf-8")
        editor_before = routes._salary_employee_editor_state_path(job_dir).read_text(
            encoding="utf-8"
        )
        self.actor = self._internal_user(22)

        requests = (
            ("post", self._job_url(job_id, "/apply"), {}),
            ("get", self._job_url(job_id, "/download"), None),
            ("get", self._job_url(job_id, "/cutting-detail/download"), None),
            ("post", self._job_url(job_id, "/employee-salary"), {}),
            ("get", self._job_url(job_id, "/employee-salary/download"), None),
            ("post", self._job_url(job_id, "/sheet-merge"), {}),
            ("get", self._job_url(job_id, "/employee-editor/needle"), None),
            (
                "post",
                self._job_url(job_id, "/employee-editor/needle/save"),
                {"editor_payload": json.dumps({"employees": []})},
            ),
            (
                "post",
                self._job_url(job_id, "/employee-editor/needle/draft"),
                {"editor_payload": json.dumps({"employees": []})},
            ),
        )
        for method, url, data in requests:
            with self.subTest(method=method, url=url):
                response = getattr(self.client, method)(url, data=data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], f"/script-tools/{self.script_id}")

        with self.app.test_request_context("/"):
            g.auth_user = dict(self.actor)
            view_model = routes.build_salary_reconcile_view_model(
                self.deps,
                self.script_id,
                job_id,
            )
        self.assertIsNone(view_model["job"])

        self.audit.assert_not_called()
        self.send_archived_file.assert_not_called()
        self.download_generated_workbooks.assert_not_called()
        self.salary_module_loader.assert_not_called()
        self.sheet_merge_module_loader.assert_not_called()
        self.save_uploaded_workbook.assert_not_called()
        self.assertEqual(
            routes._salary_reconcile_status_path(job_dir).read_text(encoding="utf-8"),
            status_before,
        )
        self.assertEqual(
            routes._salary_employee_editor_state_path(job_dir).read_text(encoding="utf-8"),
            editor_before,
        )
        self.assertFalse((job_dir / "双栏总表").exists())

        self.actor = self._internal_user(11)
        owner_download = self.client.get(self._job_url(job_id, "/download"))
        self.assertEqual(owner_download.status_code, 200)
        self.assertIn(b"archived", owner_download.data)

        self.actor = self._internal_user(33, role="admin")
        admin_download = self.client.get(self._job_url(job_id, "/employee-salary/download"))
        self.assertEqual(admin_download.status_code, 200)
        self.assertEqual(admin_download.data, b"employee-download")

    def test_legacy_job_denies_guest_but_keeps_bounded_internal_and_admin_compatibility(self) -> None:
        job_id, job_dir = self._create_cached_job()

        self.actor = self._guest_user(44)
        with self.client.session_transaction() as browser_session:
            browser_session[self.deps.session_key] = job_id
        guest_response = self.client.get(self._job_url(job_id, "/download"))
        self.assertEqual(guest_response.status_code, 302)
        self.send_archived_file.assert_not_called()

        self.actor = self._internal_user(22)
        compatible_response = self.client.get(self._job_url(job_id, "/download"))
        self.assertEqual(compatible_response.status_code, 200)
        self.assertIn(b"archived", compatible_response.data)

        with self.client.session_transaction() as browser_session:
            browser_session.pop(self.deps.session_key, None)
        no_session_response = self.client.get(self._job_url(job_id, "/download"))
        self.assertEqual(no_session_response.status_code, 302)

        self.actor = self._internal_user(33, role="admin")
        admin_response = self.client.get(self._job_url(job_id, "/download"))
        self.assertEqual(admin_response.status_code, 200)
        self.assertNotIn(
            "owner_user_id",
            routes._load_salary_reconcile_status(job_dir),
        )


if __name__ == "__main__":
    unittest.main()
