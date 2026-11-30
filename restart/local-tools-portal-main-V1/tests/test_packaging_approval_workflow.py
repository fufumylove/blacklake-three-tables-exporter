from __future__ import annotations

import io
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from flask import Flask

from packaging_approval_store import (
    archive_project as store_archive_project,
    create_project as store_create_project,
    ensure_store as ensure_packaging_approval_store,
    get_project,
    list_decisions,
    list_project_participants,
    list_projects,
    list_versions,
    soft_delete_project,
)
from portal_tools.packaging_approval.routes import register_packaging_approval_workflow_routes
from portal_tools.packaging_approval.workflow import (
    PackagingApprovalWorkflowPorts,
    PackagingApprovalWorkflowRejected,
    PackagingApprovalWorkflowService,
)


class PackagingApprovalWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="packaging-approval-workflow-")
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "packaging.db"
        ensure_packaging_approval_store(self.db_path)
        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计一",
        }
        self.participants = [
            {
                "role_key": "qa",
                "user_id": 2,
                "username": "qa_2",
                "display_name": "质检二",
            }
        ]
        self.upload_archive: list[dict[str, object]] = []
        self.audit_events: list[dict[str, object]] = []
        self.business_events: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.notifications: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.todo_syncs: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.rejected_upload_names: set[str] = set()
        self._upload_index = 0
        self._callback_lock = threading.Lock()
        self.service = self._build_service()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _store_upload(self, project_id: int, upload: object) -> dict[str, object]:
        upload_name = str(getattr(upload, "filename", "") or "")
        if upload_name in self.rejected_upload_names:
            raise ValueError("模拟单文件保存失败")
        with self._callback_lock:
            self._upload_index += 1
            index = self._upload_index
        relpath = f"{project_id}/upload-{index}.pdf"
        target = self.root / "files" / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4\nworkflow-test")
        item = {
            "original_name": f"design-{index}.pdf",
            "stored_relpath": relpath,
            "mimetype": "application/pdf",
            "size_bytes": target.stat().st_size,
            "target": target,
            "upload": upload,
        }
        self.upload_archive.append(item)
        return item

    def _build_service(self) -> PackagingApprovalWorkflowService:
        return PackagingApprovalWorkflowService(
            PackagingApprovalWorkflowPorts(
                ensure_db=lambda: self.db_path,
                current_user=lambda: self.current_user,
                current_user_id=lambda: int(self.current_user["id"]),
                display_name=lambda user: str((user or {}).get("display_name") or ""),
                participants_from_request=lambda: [dict(item) for item in self.participants],
                inspect_design_upload=lambda upload: {
                    "filename": "design.pdf",
                    "original_name": "design.pdf",
                    "suffix": ".pdf",
                    "mimetype": "application/pdf",
                },
                store_design_upload=self._store_upload,
                set_audit_context=lambda **kwargs: self.audit_events.append({"kind": "context", **kwargs}),
                record_tool_run_event=lambda **kwargs: self.audit_events.append({"kind": "run", **kwargs}),
                record_event=lambda *args, **kwargs: self.business_events.append((args, kwargs)) or {},
                notify_dingtalk=lambda *args, **kwargs: self.notifications.append((args, kwargs)),
                sync_dingtalk_todos=lambda *args, **kwargs: self.todo_syncs.append((args, kwargs)),
                decision_lock_dir=self.root / "state" / "decision_locks",
                lock_anchor_dir=self.root,
            )
        )

    def _create_project(self):
        return self.service.create_project_with_version(
            {
                "title": "Kmart Picnic Backpack",
                "keycode": "P00187",
                "customer": "Kmart",
                "description": "首轮校样",
                "version_label": "V1",
                "version_notes": "first",
            },
            object(),
        )

    def test_complete_vertical_lifecycle_preserves_upload_audit_decision_and_archive(self) -> None:
        created = self._create_project()
        project_id = int(created.project["id"])

        self.assertFalse(created.project_existed)
        self.assertEqual(created.version["version_label"], "V1")
        self.assertEqual(created.review_scope_label, "质检")
        self.assertEqual(len(self.upload_archive), 1)
        self.assertTrue(Path(self.upload_archive[0]["target"]).is_file())
        self.assertEqual(list_project_participants(self.db_path, project_id=project_id)[0]["user_id"], 2)
        self.assertEqual(self.audit_events[-1]["status"], "success")
        self.assertEqual(self.audit_events[-1]["upload_count"], 1)
        self.assertEqual(self.business_events[-1][0], ("project_created",))
        self.assertEqual(self.notifications[-1][0], ("project_created",))
        self.assertEqual(self.todo_syncs[-1][1]["reason"], "project_created")

        self.current_user = {
            "id": 2,
            "role": "user",
            "department_id": "quality",
            "display_name": "质检二",
        }
        first_version_decision = self.service.set_decision(
            project_id,
            {"role_key": "qa", "decision": "approved", "note": "尺寸确认"},
        )
        self.assertFalse(first_version_decision.duplicate)
        self.assertEqual(get_project(self.db_path, project_id)["status"], "approved_internal")

        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计一",
        }
        added = self.service.add_version(
            project_id,
            {"version_label": "", "version_notes": "second"},
            object(),
        )
        self.assertEqual(added.version["version_label"], "V2")
        self.assertEqual(get_project(self.db_path, project_id)["status"], "reviewing")
        self.assertEqual(len(self.upload_archive), 2)
        self.assertEqual(self.business_events[-1][0], ("version_uploaded",))
        self.assertEqual(self.todo_syncs[-1][1]["reason"], "version_uploaded")

        self.current_user = {
            "id": 2,
            "role": "user",
            "department_id": "quality",
            "display_name": "质检二",
        }
        decision = self.service.set_decision(
            project_id,
            {"role_key": "qa", "decision": "approved", "note": "新版尺寸确认"},
        )
        duplicate = self.service.set_decision(
            project_id,
            {"role_key": "qa", "decision": "approved", "note": "新版尺寸确认"},
        )

        self.assertFalse(decision.duplicate)
        self.assertTrue(duplicate.duplicate)
        self.assertIn("重复提交已跳过", duplicate.message)
        self.assertEqual(len(list_decisions(self.db_path, project_id=project_id)), 2)
        self.assertEqual(get_project(self.db_path, project_id)["status"], "approved_internal")
        self.assertEqual(
            [args[0] for args, _kwargs in self.business_events].count("decision_updated"),
            2,
        )

        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计一",
        }
        archived = self.service.archive_project(project_id)

        self.assertIsNotNone(archived["archived_at"])
        self.assertEqual(archived["archived_by_user_id"], 1)
        self.assertEqual(self.business_events[-1][0], ("archived",))
        self.assertEqual(self.notifications[-1][0], ("archived",))
        self.assertEqual(self.todo_syncs[-1][1]["reason"], "archived")

    def test_role_boundaries_reject_non_design_non_assignee_and_non_manager(self) -> None:
        self.current_user = {
            "id": 9,
            "role": "user",
            "department_id": "sales",
            "display_name": "营销九",
        }
        with self.assertRaisesRegex(ValueError, "只有设计部门"):
            self._create_project()

        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计一",
        }
        created = self._create_project()
        project_id = int(created.project["id"])

        self.current_user = {
            "id": 3,
            "role": "user",
            "department_id": "quality",
            "display_name": "质检三",
        }
        with self.assertRaisesRegex(PackagingApprovalWorkflowRejected, "不是这个稿件指定的审核人"):
            self.service.set_decision(project_id, {"role_key": "qa", "decision": "approved"})

        self.current_user = {
            "id": 9,
            "role": "user",
            "department_id": "sales",
            "display_name": "营销九",
        }
        with self.assertRaisesRegex(PackagingApprovalWorkflowRejected, "只有设计部门、创建人或管理员"):
            self.service.archive_project(project_id)
        self.assertIsNone(get_project(self.db_path, project_id)["archived_at"])

    def test_participants_withdraw_and_internal_complete_share_project_state_boundary(self) -> None:
        created = self._create_project()
        project_id = int(created.project["id"])
        self.current_user = {
            "id": 2,
            "role": "user",
            "department_id": "quality",
            "display_name": "质检二",
        }
        self.service.set_decision(
            project_id,
            {"role_key": "qa", "decision": "approved", "note": "确认"},
        )
        withdrawn = self.service.withdraw_decision(project_id, {"role_key": "qa"})
        self.assertTrue(withdrawn.removed)
        self.assertEqual(list_decisions(self.db_path, project_id=project_id), [])
        self.assertEqual(get_project(self.db_path, project_id)["status"], "reviewing")

        self.service.set_decision(project_id, {"role_key": "qa", "decision": "approved"})
        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计一",
        }
        completed = self.service.mark_internal_complete(project_id)
        self.assertEqual(completed.project["status"], "sent_to_customer")

        with self.assertRaisesRegex(PackagingApprovalWorkflowRejected, "当前状态"):
            self.service.update_participants(project_id)

    def test_completion_cannot_race_with_withdraw_or_participant_scope_change(self) -> None:
        for competing_action in ("withdraw", "participants"):
            with self.subTest(competing_action=competing_action):
                self.tearDown()
                self.setUp()
                created = self._create_project()
                project_id = int(created.project["id"])
                self.current_user = {
                    "id": 99,
                    "role": "admin",
                    "department_id": "admin",
                    "display_name": "管理员",
                }
                self.service.set_decision(
                    project_id,
                    {"role_key": "qa", "decision": "approved"},
                )
                if competing_action == "participants":
                    self.participants = [
                        {
                            "role_key": "sales",
                            "user_id": 3,
                            "username": "sales_3",
                            "display_name": "营销三",
                        }
                    ]
                barrier = threading.Barrier(2)

                def complete():
                    barrier.wait(timeout=5)
                    try:
                        return self.service.mark_internal_complete(project_id)
                    except PackagingApprovalWorkflowRejected as exc:
                        return exc

                def compete():
                    barrier.wait(timeout=5)
                    try:
                        if competing_action == "withdraw":
                            return self.service.withdraw_decision(project_id, {"role_key": "qa"})
                        return self.service.update_participants(project_id)
                    except PackagingApprovalWorkflowRejected as exc:
                        return exc

                with ThreadPoolExecutor(max_workers=2) as executor:
                    results = [executor.submit(complete), executor.submit(compete)]
                    [future.result(timeout=10) for future in results]

                project = get_project(self.db_path, project_id)
                decisions = list_decisions(
                    self.db_path,
                    project_id=project_id,
                    version_id=int(project["current_version_id"]),
                )
                if project["status"] == "sent_to_customer":
                    self.assertTrue(decisions)
                    self.assertEqual(
                        list_project_participants(self.db_path, project_id=project_id)[0]["role_key"],
                        "qa",
                    )
                else:
                    self.assertEqual(project["status"], "reviewing")

    def test_decision_lock_serializes_concurrent_duplicate_submissions(self) -> None:
        created = self._create_project()
        project_id = int(created.project["id"])
        self.current_user = {
            "id": 2,
            "role": "user",
            "department_id": "quality",
            "display_name": "质检二",
        }
        barrier = threading.Barrier(2)

        def submit():
            barrier.wait(timeout=5)
            return self.service.set_decision(
                project_id,
                {"role_key": "qa", "decision": "approved", "note": "并发确认"},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: submit(), range(2)))

        self.assertEqual(sorted(result.duplicate for result in results), [False, True])
        self.assertEqual(len(list_decisions(self.db_path, project_id=project_id)), 1)
        lock_files = list((self.root / "state" / "decision_locks").glob("*.lock"))
        self.assertEqual(len(lock_files), 1)
        self.assertEqual(
            [args[0] for args, _kwargs in self.business_events].count("decision_updated"),
            1,
        )

    def test_registered_routes_keep_snapshot_contract_and_module_ownership(self) -> None:
        app = Flask(__name__)
        register_packaging_approval_workflow_routes(app, self.service)
        contracts = {
            rule.endpoint: (rule.rule, sorted(rule.methods - {"HEAD", "OPTIONS"}))
            for rule in app.url_map.iter_rules()
            if rule.endpoint != "static"
        }

        self.assertEqual(
            contracts,
            {
                "create_packaging_approval_project_route": ("/packaging-approval/projects", ["POST"]),
                "add_packaging_approval_version_route": (
                    "/packaging-approval/projects/<int:project_id>/versions",
                    ["POST"],
                ),
                "set_packaging_approval_decision_route": (
                    "/packaging-approval/projects/<int:project_id>/decisions",
                    ["POST"],
                ),
                "archive_packaging_approval_project_route": (
                    "/packaging-approval/projects/<int:project_id>/archive",
                    ["POST"],
                ),
                "set_packaging_approval_participants_route": (
                    "/packaging-approval/projects/<int:project_id>/participants",
                    ["POST"],
                ),
                "withdraw_packaging_approval_decision_route": (
                    "/packaging-approval/projects/<int:project_id>/decisions/withdraw",
                    ["POST"],
                ),
                "send_packaging_approval_to_customer_route": (
                    "/packaging-approval/projects/<int:project_id>/send-to-customer",
                    ["POST"],
                ),
            },
        )
        for endpoint in contracts:
            self.assertEqual(app.view_functions[endpoint].__module__, "portal_tools.packaging_approval.routes")

    def test_home_upload_stays_on_packaging_approval_home(self) -> None:
        app = Flask(__name__)
        app.secret_key = "packaging-approval-route-test"
        app.add_url_rule(
            "/packaging-approval",
            endpoint="packaging_approval_home",
            view_func=lambda: "home",
        )
        register_packaging_approval_workflow_routes(app, self.service)

        with app.test_client() as client:
            response = client.post(
                "/packaging-approval/projects",
                data={
                    "title": "Kmart Picnic Backpack",
                    "version_label": "V1",
                    "version_file": (io.BytesIO(b"%PDF-1.4\nroute-test"), "design.pdf"),
                },
                content_type="multipart/form-data",
            )

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/packaging-approval")
            projects = list_projects(self.db_path)
            self.assertEqual(len(projects), 1)
            self.assertEqual(len(list_versions(self.db_path, project_id=int(projects[0]["id"]))), 1)
            with client.session_transaction() as session_state:
                flashes = list(session_state.get("_flashes") or [])

        self.assertTrue(flashes)
        self.assertIn("已返回工具首页", flashes[-1][1])
        self.assertNotIn("AI 正在检查", flashes[-1][1])
        self.assertEqual(
            self.notifications[-1][1]["extra_fields"],
            [("AI预审", "进入稿件详情后可开始")],
        )

    def test_home_batch_upload_creates_one_project_per_filename(self) -> None:
        app = Flask(__name__)
        app.secret_key = "packaging-approval-batch-route-test"
        app.add_url_rule(
            "/packaging-approval",
            endpoint="packaging_approval_home",
            view_func=lambda: "home",
        )
        register_packaging_approval_workflow_routes(app, self.service)

        with app.test_client() as client:
            response = client.post(
                "/packaging-approval/projects",
                data={
                    "title": "批量时忽略这个名称",
                    "version_label": "V1",
                    "version_file": [
                        (io.BytesIO(b"%PDF-1.4\nbatch-a"), "Kmart Artwork A.pdf"),
                        (io.BytesIO(b"%PDF-1.4\nbatch-b"), "Kmart Artwork B.pdf"),
                    ],
                },
                content_type="multipart/form-data",
            )

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/packaging-approval")
            projects = list_projects(self.db_path)
            self.assertEqual(
                sorted(str(project["title"]) for project in projects),
                ["Kmart Artwork A", "Kmart Artwork B"],
            )
            self.assertTrue(
                all(
                    len(list_versions(self.db_path, project_id=int(project["id"]))) == 1
                    for project in projects
                )
            )
            with client.session_transaction() as session_state:
                flashes = list(session_state.get("_flashes") or [])

        self.assertEqual(len(self.notifications), 2)
        self.assertIn("批量上传完成：成功 2 个（新建 2、更新 0），失败 0 个", flashes[-1][1])

    def test_home_batch_upload_rejects_more_than_twenty_files_without_writes(self) -> None:
        app = Flask(__name__)
        app.secret_key = "packaging-approval-batch-limit-test"
        app.add_url_rule(
            "/packaging-approval",
            endpoint="packaging_approval_home",
            view_func=lambda: "home",
        )
        register_packaging_approval_workflow_routes(app, self.service)

        with app.test_client() as client:
            response = client.post(
                "/packaging-approval/projects",
                data={
                    "version_file": [
                        (io.BytesIO(b"%PDF-1.4\nlimit-test"), f"Artwork {index}.pdf")
                        for index in range(21)
                    ],
                },
                content_type="multipart/form-data",
            )
            with client.session_transaction() as session_state:
                flashes = list(session_state.get("_flashes") or [])

        self.assertEqual(response.status_code, 302)
        self.assertEqual(list_projects(self.db_path), [])
        self.assertIn("一次最多上传 20 个文件", flashes[-1][1])

    def test_home_batch_upload_keeps_successes_when_one_file_fails(self) -> None:
        self.rejected_upload_names.add("Broken Artwork.pdf")
        app = Flask(__name__)
        app.secret_key = "packaging-approval-batch-partial-test"
        app.add_url_rule(
            "/packaging-approval",
            endpoint="packaging_approval_home",
            view_func=lambda: "home",
        )
        register_packaging_approval_workflow_routes(app, self.service)

        with app.test_client() as client:
            response = client.post(
                "/packaging-approval/projects",
                data={
                    "version_file": [
                        (io.BytesIO(b"%PDF-1.4\ngood-a"), "Good Artwork A.pdf"),
                        (io.BytesIO(b"%PDF-1.4\nbroken"), "Broken Artwork.pdf"),
                        (io.BytesIO(b"%PDF-1.4\ngood-b"), "Good Artwork B.pdf"),
                    ],
                },
                content_type="multipart/form-data",
            )
            with client.session_transaction() as session_state:
                flashes = list(session_state.get("_flashes") or [])

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            sorted(str(project["title"]) for project in list_projects(self.db_path)),
            ["Good Artwork A", "Good Artwork B"],
        )
        self.assertEqual(len(self.notifications), 2)
        self.assertIn("成功 2 个（新建 2、更新 0），失败 1 个", flashes[-1][1])
        self.assertIn("Broken Artwork.pdf：模拟单文件保存失败", flashes[-1][1])

    def test_home_upload_template_exposes_batch_file_selection(self) -> None:
        template = (Path(__file__).parents[1] / "templates" / "packaging_approval.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('name="version_file" accept=".pdf,.ai', template)
        self.assertIn('multiple required', template)
        self.assertIn("一次最多 20 个文件", template)

    def test_workflow_modules_do_not_use_global_binding_injection(self) -> None:
        package_dir = Path(__file__).parents[1] / "portal_tools" / "packaging_approval"
        for name in ("workflow.py", "routes.py"):
            with self.subTest(name=name):
                self.assertNotIn("globals().update", (package_dir / name).read_text(encoding="utf-8"))


class PackagingApprovalWorkflowAtomicityTests(unittest.TestCase):
    """Regression coverage for retry, terminal-state and concurrency gates."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="packaging-approval-atomicity-")
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "packaging.db"
        ensure_packaging_approval_store(self.db_path)
        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计",
        }
        self.participants = [
            {"role_key": "qa", "user_id": 2, "username": "qa", "display_name": "质检"}
        ]
        self.fail_at = ""
        self.notification_result: dict[str, int] = {}
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.upload_index = 0
        self.fail_store_indices: set[int] = set()
        self.store_delay_seconds: dict[int, float] = {}
        self.fail_store_uploads: set[object] = set()
        self.store_upload_delays: dict[object, float] = {}
        self.upload_barrier: threading.Barrier | None = None
        self._lock = threading.Lock()
        self.service = PackagingApprovalWorkflowService(
            PackagingApprovalWorkflowPorts(
                ensure_db=lambda: self.db_path,
                current_user=lambda: dict(self.current_user),
                current_user_id=lambda: int(self.current_user["id"]),
                display_name=lambda user: str((user or {}).get("display_name") or ""),
                participants_from_request=lambda: [dict(item) for item in self.participants],
                inspect_design_upload=lambda upload: self._record("inspect", upload) or {},
                store_design_upload=self._store_upload,
                set_audit_context=lambda **kwargs: self._record("audit_context", **kwargs),
                record_tool_run_event=lambda **kwargs: self._record("tool_run", **kwargs),
                record_event=lambda *args, **kwargs: self._record("event", *args, **kwargs),
                notify_dingtalk=self._notify,
                sync_dingtalk_todos=lambda *args, **kwargs: self._record("todo", *args, **kwargs),
                decision_lock_dir=self.root / "locks",
                lock_anchor_dir=self.root,
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _record(self, name: str, *args: object, **kwargs: object) -> dict[str, object]:
        self.calls.append((name, args, kwargs))
        if self.fail_at == name:
            raise RuntimeError(f"forced {name}")
        return {}

    def _notify(self, *args: object, **kwargs: object) -> dict[str, int]:
        self._record("notify", *args, **kwargs)
        return dict(self.notification_result)

    def _store_upload(self, project_id: int, upload: object) -> dict[str, object]:
        if self.upload_barrier is not None:
            self.upload_barrier.wait(timeout=5)
        with self._lock:
            self.upload_index += 1
            index = self.upload_index
        self._record("store", project_id, upload)
        if index in self.fail_store_indices or upload in self.fail_store_uploads:
            raise RuntimeError(f"forced store index {index}")
        time.sleep(
            max(
                self.store_delay_seconds.get(index, 0.0),
                self.store_upload_delays.get(upload, 0.0),
            )
        )
        target = self.root / "files" / str(project_id) / f"{index}.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4\nworkflow-atomicity\n%%EOF")
        return {
            "original_name": f"{index}.pdf",
            "stored_relpath": f"{project_id}/{index}.pdf",
            "mimetype": "application/pdf",
            "size_bytes": target.stat().st_size,
        }

    def _create(self, *, title: str = "Atomic", upload: object | None = None):
        return self.service.create_project_with_version(
            {"title": title, "keycode": "K", "customer": "C", "version_label": "V1"},
            object() if upload is None else upload,
        )

    def _as_qa(self) -> None:
        self.current_user = {
            "id": 2,
            "role": "user",
            "department_id": "quality",
            "display_name": "质检",
        }

    def test_failed_first_upload_leaves_no_project_or_participants(self) -> None:
        self.fail_at = "store"
        with self.assertRaisesRegex(RuntimeError, "forced store"):
            self._create(title="failed-first")
        self.assertEqual(list_projects(self.db_path, query="failed-first"), [])

    def test_failed_existing_reupload_preserves_participants(self) -> None:
        created = self._create(title="existing")
        project_id = int(created.project["id"])
        before = list_project_participants(self.db_path, project_id=project_id)
        self.participants = [
            {"role_key": "sales", "user_id": 3, "username": "sales", "display_name": "营销"}
        ]
        self.fail_at = "store"
        with self.assertRaisesRegex(RuntimeError, "forced store"):
            self._create(title="existing")
        self.assertEqual(list_project_participants(self.db_path, project_id=project_id), before)

    def test_failed_uploader_never_deletes_preexisting_empty_project(self) -> None:
        existing = store_create_project(
            self.db_path,
            title="existing-empty",
            keycode="K",
            customer="C",
            created_by_user_id=88,
        )
        self.fail_at = "store"
        with self.assertRaisesRegex(RuntimeError, "forced store"):
            self._create(title="existing-empty")
        self.assertIsNotNone(get_project(self.db_path, int(existing["id"])))

    def test_notification_failure_rolls_back_audit_and_retry_uses_one_label(self) -> None:
        created = self._create(title="notify-retry")
        project_id = int(created.project["id"])
        before = list_versions(self.db_path, project_id=project_id)
        self.fail_at = "notify"
        with self.assertRaisesRegex(RuntimeError, "forced notify"):
            self.service.add_version(project_id, {"version_label": ""}, object())
        self.assertEqual(list_versions(self.db_path, project_id=project_id), before)
        add_runs = [
            kwargs
            for name, _args, kwargs in self.calls
            if name == "tool_run" and (kwargs.get("metadata") or {}).get("action") == "add_version"
        ]
        self.assertFalse(any(item.get("status") == "success" for item in add_runs))

        self.fail_at = ""
        retried = self.service.add_version(project_id, {"version_label": ""}, object())
        self.assertEqual(retried.version["version_label"], "V2")
        self.assertEqual(sorted(item["version_label"] for item in list_versions(self.db_path, project_id=project_id)), ["V1", "V2"])

    def test_notification_failure_result_uses_same_compensation_path(self) -> None:
        created = self._create(title="notify-result")
        project_id = int(created.project["id"])
        before = list_versions(self.db_path, project_id=project_id)
        self.notification_result = {"sent": 0, "skipped": 0, "failed": 1}
        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            self.service.add_version(project_id, {"version_label": ""}, object())
        self.assertEqual(list_versions(self.db_path, project_id=project_id), before)

    def test_todo_failure_never_announces_or_leaves_an_orphan_file(self) -> None:
        created = self._create(title="todo-compensation")
        project_id = int(created.project["id"])
        before_notifications = sum(name == "notify" for name, _args, _kwargs in self.calls)
        before_files = set((self.root / "files").rglob("*.pdf"))
        self.fail_at = "todo"

        with self.assertRaisesRegex(RuntimeError, "forced todo"):
            self.service.add_version(project_id, {"version_label": ""}, object())

        self.assertEqual(sum(name == "notify" for name, _args, _kwargs in self.calls), before_notifications)
        self.assertEqual(set((self.root / "files").rglob("*.pdf")), before_files)
        self.assertEqual(len(list_versions(self.db_path, project_id=project_id)), 1)

    def test_archive_delivery_failure_rolls_back_and_retry_records_one_event(self) -> None:
        created = self._create(title="archive-compensation")
        project_id = int(created.project["id"])
        before_archive_events = sum(
            name == "event" and args and args[0] == "archived"
            for name, args, _kwargs in self.calls
        )
        self.notification_result = {"sent": 0, "skipped": 0, "failed": 1}

        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            self.service.archive_project(project_id)
        self.assertIsNone(get_project(self.db_path, project_id)["archived_at"])

        self.notification_result = {}
        self.service.archive_project(project_id)
        self.assertEqual(
            sum(
                name == "event" and args and args[0] == "archived"
                for name, args, _kwargs in self.calls
            )
            - before_archive_events,
            1,
        )

    def test_decision_delivery_failure_rolls_back_decision_and_status(self) -> None:
        created = self._create(title="decision-compensation")
        project_id = int(created.project["id"])
        self._as_qa()
        self.notification_result = {"sent": 0, "skipped": 0, "failed": 1}

        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            self.service.set_decision(
                project_id,
                {"role_key": "qa", "decision": "changes_requested", "note": "修改"},
            )

        self.assertEqual(list_decisions(self.db_path, project_id=project_id), [])
        self.assertEqual(get_project(self.db_path, project_id)["status"], "reviewing")

    def test_adjacent_transition_delivery_failures_restore_previous_state(self) -> None:
        created = self._create(title="adjacent-compensation")
        project_id = int(created.project["id"])
        original_participants = list_project_participants(self.db_path, project_id=project_id)
        self.participants = [
            {"role_key": "sales", "user_id": 3, "username": "sales", "display_name": "营销"}
        ]
        self.notification_result = {"sent": 0, "skipped": 0, "failed": 1}
        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            self.service.update_participants(project_id)
        self.assertEqual(
            [
                (item["role_key"], item["user_id"], item["username"], item["display_name"])
                for item in list_project_participants(self.db_path, project_id=project_id)
            ],
            [
                (item["role_key"], item["user_id"], item["username"], item["display_name"])
                for item in original_participants
            ],
        )

        self.notification_result = {}
        self._as_qa()
        self.service.set_decision(project_id, {"role_key": "qa", "decision": "approved"})
        self.notification_result = {"sent": 0, "skipped": 0, "failed": 1}
        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            self.service.withdraw_decision(project_id, {"role_key": "qa"})
        self.assertEqual(len(list_decisions(self.db_path, project_id=project_id)), 1)
        self.assertEqual(get_project(self.db_path, project_id)["status"], "approved_internal")

        self.current_user = {
            "id": 1,
            "role": "user",
            "department_id": "design",
            "display_name": "设计",
        }
        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            self.service.mark_internal_complete(project_id)
        restored = get_project(self.db_path, project_id)
        self.assertEqual(restored["status"], "approved_internal")
        self.assertIsNone(restored["sent_at"])
        self.assertIsNone(restored["sent_by_user_id"])

    def test_normalized_identity_and_max_version_number_are_durable(self) -> None:
        first = self._create(title="Acme  Pack")
        second = self._create(title="Acme Pack")
        self.assertEqual(int(first.project["id"]), int(second.project["id"]))
        project_id = int(first.project["id"])

        self.service.add_version(project_id, {"version_label": "V3"}, object())
        automatic = self.service.add_version(project_id, {"version_label": ""}, object())
        self.assertEqual(automatic.version["version_label"], "V4")
        labels = [str(item["version_label"]) for item in list_versions(self.db_path, project_id=project_id)]
        self.assertEqual(len(labels), len(set(labels)))

    def test_identity_lookup_is_not_bounded_by_list_pagination(self) -> None:
        target = store_create_project(
            self.db_path,
            title="Repeated",
            keycode="TARGET",
            customer="C",
        )
        for index in range(101):
            store_create_project(
                self.db_path,
                title="Repeated",
                keycode=f"OTHER-{index}",
                customer="C",
            )

        result = self.service.create_project_with_version(
            {"title": "Repeated", "keycode": "TARGET", "customer": "C", "version_label": "V1"},
            object(),
        )
        self.assertEqual(int(result.project["id"]), int(target["id"]))

    def test_terminal_projects_reject_decisions_without_side_effects(self) -> None:
        for terminal in ("archived", "deleted"):
            with self.subTest(terminal=terminal):
                self.tearDown()
                self.setUp()
                created = self._create(title=f"terminal-{terminal}")
                project_id = int(created.project["id"])
                if terminal == "archived":
                    store_archive_project(self.db_path, project_id=project_id, archived_by_user_id=1)
                else:
                    soft_delete_project(self.db_path, project_id=project_id, deleted_by_user_id=1)
                self._as_qa()
                before_calls = len(self.calls)
                with self.assertRaisesRegex(PackagingApprovalWorkflowRejected, "已存档|已删除"):
                    self.service.set_decision(project_id, {"role_key": "qa", "decision": "approved"})
                self.assertEqual(list_decisions(self.db_path, project_id=project_id), [])
                self.assertEqual(len(self.calls), before_calls)

    def test_repeated_archive_is_side_effect_idempotent(self) -> None:
        created = self._create(title="archive-idempotent")
        project_id = int(created.project["id"])
        self.service.archive_project(project_id)
        counts = {name: sum(item[0] == name for item in self.calls) for name in ("event", "notify", "todo")}
        self.service.archive_project(project_id)
        self.assertEqual(
            {name: sum(item[0] == name for item in self.calls) for name in counts},
            counts,
        )

    def test_concurrent_identity_and_version_labels_are_serialized(self) -> None:
        self.upload_barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            created = list(executor.map(lambda _index: self._create(title="same-identity"), range(2)))
        projects = list_projects(self.db_path, query="same-identity", limit=10)
        self.assertEqual(len(projects), 1)
        project_id = int(projects[0]["id"])
        self.assertEqual(sorted(item.project_existed for item in created), [False, True])
        self.assertEqual(sorted(item["version_label"] for item in list_versions(self.db_path, project_id=project_id)), ["V1", "V2"])

        self.upload_barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda _index: self.service.add_version(project_id, {"version_label": ""}, object()), range(2)))
        self.assertEqual(
            sorted(item["version_label"] for item in list_versions(self.db_path, project_id=project_id)),
            ["V1", "V2", "V3", "V4"],
        )

    def test_concurrent_failed_uploader_cannot_delete_successful_peer(self) -> None:
        self.upload_barrier = threading.Barrier(2)
        self.fail_store_indices = {1}

        def create(_index: int):
            try:
                return self._create(title="mixed-race")
            except RuntimeError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(create, range(2)))

        self.assertEqual(sum(not isinstance(item, Exception) for item in results), 1)
        projects = list_projects(self.db_path, query="mixed-race", limit=10)
        self.assertEqual(len(projects), 1)
        self.assertEqual(len(list_versions(self.db_path, project_id=int(projects[0]["id"]))), 1)

    def test_failed_project_creator_waits_for_successful_shared_identity_peer(self) -> None:
        self.upload_barrier = threading.Barrier(2)
        self.fail_store_uploads = {"creator-fails"}
        self.store_upload_delays = {"peer-succeeds": 0.25}

        def create(upload: str):
            try:
                return self._create(title="creator-cleanup-race", upload=upload)
            except RuntimeError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            creator = executor.submit(create, "creator-fails")
            deadline = time.monotonic() + 2
            while self.upload_barrier.n_waiting < 1 and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(self.upload_barrier.n_waiting, 1)
            peer = executor.submit(create, "peer-succeeds")
            results = [creator.result(timeout=5), peer.result(timeout=5)]

        self.assertEqual(sum(not isinstance(item, Exception) for item in results), 1)
        projects = list_projects(self.db_path, query="creator-cleanup-race", limit=10)
        self.assertEqual(len(projects), 1)
        self.assertEqual(len(list_versions(self.db_path, project_id=int(projects[0]["id"]))), 1)

    def test_casefold_equivalent_identity_uses_one_cleanup_lock(self) -> None:
        self.upload_barrier = threading.Barrier(2)
        self.fail_store_indices = {1}
        self.store_delay_seconds = {2: 0.35}

        def create(title: str):
            try:
                return self._create(title=title)
            except RuntimeError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(create, ("Straße", "STRASSE")))

        self.assertEqual(sum(not isinstance(item, Exception) for item in results), 1)
        projects = list_projects(self.db_path, limit=10)
        self.assertEqual(len(projects), 1)
        self.assertEqual(len(list_versions(self.db_path, project_id=int(projects[0]["id"]))), 1)

    def test_shared_identity_lock_covers_discovery_through_commit(self) -> None:
        original_lock = self.service._identity_lock
        original_find = self.service._find_active_project
        shared_depth = 0

        @contextmanager
        def traced_lock(identity, *, shared=False):
            nonlocal shared_depth
            with original_lock(identity, shared=shared):
                if shared:
                    shared_depth += 1
                try:
                    yield
                finally:
                    if shared:
                        shared_depth -= 1

        def guarded_find(*, title, keycode, customer):
            self.assertGreater(shared_depth, 0)
            return original_find(title=title, keycode=keycode, customer=customer)

        with mock.patch.object(self.service, "_identity_lock", side_effect=traced_lock), mock.patch.object(
            self.service,
            "_find_active_project",
            side_effect=guarded_find,
        ):
            result = self._create(title="lock-covers-discovery")

        self.assertEqual(len(list_versions(self.db_path, project_id=int(result.project["id"]))), 1)


if __name__ == "__main__":
    unittest.main()
