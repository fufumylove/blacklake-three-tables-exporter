from __future__ import annotations

import hashlib
import io
import re
import secrets
import tempfile
import unittest
import uuid
from dataclasses import fields
from pathlib import Path

from flask import Flask, redirect, request, session, url_for
from PIL import Image

from portal_tools.product_library.candidate_routes import (
    MAX_CANDIDATE_UPLOAD_REQUEST_BYTES,
    CandidatePoolRouteDeps,
    register_candidate_pool_routes,
)
from portal_tools.product_library.candidate_store import (
    add_candidate_asset,
    add_candidate_source,
    add_candidate_tag,
    create_candidate_blob,
    create_candidate_item,
    ensure_candidate_store,
    get_candidate_item,
    link_candidate_to_product,
    list_manual_candidate_tag_history,
)
from product_library_store import (
    create_category,
    ensure_store,
    list_categories,
    upsert_product,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CandidatePoolRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "product_library.db"
        self.asset_root = self.root / "assets"
        self.asset_root.mkdir()
        self.intake_root = self.root / "candidate_intake"
        self.intake_root.mkdir()
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)
        self.category = create_category(self.db_path, name="午餐包", user_id=1)
        self.editor_allowed = False
        self.csrf_token = "candidate-route-csrf-token"
        self.created_product_calls: list[dict[str, object]] = []
        self.upload_calls: list[dict[str, object]] = []
        self.upload_error: Exception | None = None
        self.upload_result: dict[str, object] = {}
        self.logged_uploads: list[dict[str, object]] = []
        self.intake_list_calls: list[dict[str, object]] = []
        self.intake_stats_calls: list[Path] = []
        self.candidate, self.asset = self._create_candidate()
        self.intake_item_id = str(uuid.uuid4())
        self.intake_batch_id = str(uuid.uuid4())
        intake_payload = self._png_bytes((82, 54, 140))
        intake_digest = hashlib.sha256(intake_payload).hexdigest()
        self.intake_asset_path = self.intake_root / f"blobs/{intake_digest[:2]}/{intake_digest}.png"
        self.intake_asset_path.parent.mkdir(parents=True)
        self.intake_asset_path.write_bytes(intake_payload)
        self.intake_item = {
            "id": self.intake_item_id,
            "item_id": self.intake_item_id,
            "batch_id": self.intake_batch_id,
            "blob_sha256": intake_digest,
            "original_name": "待整理午餐包.png",
            "original_filename": "待整理午餐包.png",
            "stored_relpath": self.intake_asset_path.relative_to(self.intake_root).as_posix(),
            "suffix": ".png",
            "mimetype": "image/png",
            "size_bytes": len(intake_payload),
            "width": 24,
            "height": 18,
            "sort_order": 0,
        }
        self.intake_batches = [
            {
                "id": self.intake_batch_id,
                "status": "pending",
                "note": "同一客户提供的夏季午餐包",
                "created_at": 1_789_000_000,
                "item_count": 1,
                "items": [dict(self.intake_item)],
            }
        ]
        self.upload_result = {
            "batch_id": self.intake_batch_id,
            "status": "pending",
            "candidate_ids": [],
            "created": 1,
            "reused": 0,
            "asset_count": 2,
            "items": [dict(self.intake_item)],
        }
        self.app = self._build_app(create_hook=self._create_product_hook)
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _png_bytes(self, color: tuple[int, int, int] = (26, 124, 132)) -> bytes:
        target = self.root / "source.png"
        Image.new("RGB", (24, 18), color).save(target, format="PNG")
        payload = target.read_bytes()
        target.unlink()
        return payload

    def _create_candidate(self, *, color: tuple[int, int, int] = (26, 124, 132)):
        payload = self._png_bytes(color)
        digest = hashlib.sha256(payload).hexdigest()
        relpath = f"candidate_pool/blobs/{digest[:2]}/{digest}.png"
        target = self.asset_root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        create_candidate_blob(
            self.db_path,
            sha256=digest,
            stored_relpath=relpath,
            mimetype="image/png",
            size_bytes=len(payload),
            width=24,
            height=18,
        )
        candidate = create_candidate_item(
            self.db_path,
            content_hash=digest,
            category_id=int(self.category["id"]),
            category_source="ai",
            category_confidence=None,
            category_evidence=["visual-audit:category"],
        )
        asset = add_candidate_asset(
            self.db_path,
            candidate_id=candidate["id"],
            blob_sha256=digest,
            asset_role="primary",
            original_name="午餐包正面.png",
        )
        add_candidate_source(
            self.db_path,
            candidate_id=candidate["id"],
            source_type="loose",
            source_ref="王文昭整理/午餐包正面.png",
            original_name="午餐包正面.png",
            metadata={"owner": "王文昭"},
        )
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="type",
            tag_value="保温午餐包",
            source="ai",
            confidence=None,
            evidence=["visual-audit:type"],
        )
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="style",
            tag_value="简约",
            source="import",
            confidence=0.8,
            evidence=["manifest:style"],
        )
        return candidate, asset

    def _create_product_hook(self, **kwargs):
        self.created_product_calls.append(dict(kwargs))
        return {"id": 88, "keycode": kwargs["product_fields"]["keycode"]}

    def _save_candidate_intake_uploads(self, **kwargs):
        uploads = list(kwargs.get("uploads") or [])
        call = {
            **kwargs,
            "uploads": uploads,
            "filenames": [str(getattr(upload, "filename", "") or "") for upload in uploads],
            "payloads": [upload.stream.read() for upload in uploads],
        }
        self.upload_calls.append(call)
        if self.upload_error is not None:
            raise self.upload_error
        return dict(self.upload_result)

    def _list_candidate_intake_batches(self, db_path, **kwargs):
        self.intake_list_calls.append({"db_path": db_path, **kwargs})
        return [dict(batch) for batch in self.intake_batches]

    def _get_candidate_intake_item(self, db_path, item_id):
        if db_path == self.db_path and str(item_id) == self.intake_item_id:
            return dict(self.intake_item)
        return None

    def _candidate_intake_stats(self, db_path):
        self.intake_stats_calls.append(db_path)
        return {
            "pending_batch_total": 1,
            "pending_item_total": 1,
            "completed_batch_total": 0,
        }

    def _safe_candidate_intake_source_path(self, intake_root, source):
        if (
            Path(intake_root) == self.intake_root
            and str(source.get("item_id", source.get("id"))) == self.intake_item_id
        ):
            return self.intake_asset_path
        return None

    def _log_saved_upload(self, saved_path, *, field_name: str, original_name: str) -> None:
        self.logged_uploads.append(
            {
                "saved_path": saved_path,
                "field_name": field_name,
                "original_name": original_name,
            }
        )

    def _build_app(self, *, create_hook):
        app = Flask(
            __name__,
            template_folder=str(PROJECT_ROOT / "templates"),
            static_folder=str(PROJECT_ROOT / "static"),
        )
        app.config.update(TESTING=True, SECRET_KEY="candidate-route-test-secret")
        app.jinja_env.filters["datetime_human"] = lambda value: str(value or "")

        @app.get("/")
        def index():
            return "index"

        @app.get("/login")
        def login():
            return "login"

        @app.get("/favicon.ico")
        def favicon():
            return "", 204

        @app.post("/logout")
        def logout():
            return "logout"

        for endpoint, path in (
            ("account_workbench", "/account"),
            ("account_history", "/history"),
            ("admin_users", "/admin"),
            ("account_password", "/password"),
            ("product_library_home", "/product-library"),
        ):
            app.add_url_rule(path, endpoint=endpoint, view_func=lambda: "ok")

        @app.before_request
        def require_login():
            if request.endpoint in {"login", "favicon", "static"}:
                return None
            if not session.get("logged_in"):
                return redirect(url_for("login"))
            return None

        def page_context():
            return {
                "company_name": "测试公司",
                "portal_title": "",
                "auth_user": {"id": 7, "username": "viewer"},
                "auth_user_name": "查看用户",
                "auth_user_job_title": "设计",
                "auth_is_admin": False,
            }

        def require_editor():
            if self.editor_allowed:
                return None
            return "forbidden", 403

        register_candidate_pool_routes(
            app,
            CandidatePoolRouteDeps(
                ensure_db=lambda: self.db_path,
                asset_root=lambda: self.asset_root,
                page_context=page_context,
                can_edit=lambda: self.editor_allowed,
                require_editor=require_editor,
                current_user_id=lambda: 7,
                list_categories=list_categories,
                csrf_token=lambda: self.csrf_token,
                csrf_validator=lambda value: secrets.compare_digest(
                    value, self.csrf_token
                ),
                candidate_intake_root=lambda: self.intake_root,
                save_candidate_intake_uploads=self._save_candidate_intake_uploads,
                list_candidate_intake_batches=self._list_candidate_intake_batches,
                get_candidate_intake_item=self._get_candidate_intake_item,
                candidate_intake_stats=self._candidate_intake_stats,
                safe_candidate_intake_source_path=self._safe_candidate_intake_source_path,
                create_product_from_candidate=create_hook,
                log_saved_upload=self._log_saved_upload,
            ),
        )
        return app

    def _form(self, **values: object) -> dict[str, object]:
        return {"csrf_token": self.csrf_token, **values}

    def _login(self, client=None) -> None:
        target = client or self.client
        with target.session_transaction() as browser_session:
            browser_session["logged_in"] = True

    def test_candidate_images_show_the_full_product_with_breathing_room(self) -> None:
        template = (PROJECT_ROOT / "templates" / "product_library_candidates.html").read_text(
            encoding="utf-8"
        )
        product_template = (PROJECT_ROOT / "templates" / "product_library.html").read_text(
            encoding="utf-8"
        )
        styles = (PROJECT_ROOT / "static" / "candidate_pool.css").read_text(
            encoding="utf-8"
        )

        frame_rule = styles.split(
            ".candidate-pool-page .candidate-card-image,", 1
        )[1].split("}", 1)[0]
        image_rule = styles.split(
            ".candidate-pool-page .candidate-card-image img {", 1
        )[1].split("}", 1)[0]
        hover_rule = styles.split(
            ".candidate-pool-page .candidate-card-image:hover img {", 1
        )[1].split("}", 1)[0]
        detail_image_rule = styles.split(
            ".candidate-pool-page .candidate-detail-images img {", 1
        )[1].split("}", 1)[0]

        self.assertIn(
            "v='20260821-candidate-page-jump-1-source-attribution-2'",
            template,
        )
        self.assertIn("filename='candidate_pool.css'", template)
        self.assertNotIn("candidate_pool.css", product_template)
        self.assertIn("padding: 12px;", frame_rule)
        self.assertIn("position: absolute;", image_rule)
        self.assertIn("inset: 12px;", image_rule)
        self.assertIn("width: calc(100% - 24px);", image_rule)
        self.assertIn("height: calc(100% - 24px);", image_rule)
        self.assertIn("object-fit: contain;", image_rule)
        self.assertIn("object-position: center;", image_rule)
        self.assertNotIn("object-fit: cover;", image_rule)
        self.assertIn("transform: none;", hover_rule)
        self.assertIn("width: auto;", detail_image_rule)
        self.assertIn("height: auto;", detail_image_rule)
        self.assertIn("max-width: 100%;", detail_image_rule)
        self.assertIn("max-height: 480px;", detail_image_rule)

    def test_login_required_and_viewer_sees_upload_entry_without_maintenance_controls(self) -> None:
        anonymous = self.client.get("/product-library/candidates")
        self.assertEqual(anonymous.status_code, 302)
        self.assertTrue(anonymous.headers["Location"].endswith("/login"))

        self._login()
        response = self.client.get("/product-library/candidates")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertIn("已分类候选库", body)
        self.assertIn("保温午餐包", body)
        self.assertIn("AI", body)
        self.assertNotIn("人工品类", body)
        self.assertIn('href="/product-library/candidates/uploads"', body)
        self.assertIn('id="candidate-upload-dialog"', body)
        self.assertIn('action="/product-library/candidates/upload"', body)
        self.assertIn('name="candidate_images"', body)
        self.assertIn('name="candidate_note"', body)
        self.assertIn('maxlength="2000"', body)
        operation_match = re.search(
            r'name="operation_token" value="([^"]+)"', body
        )
        self.assertIsNotNone(operation_match)
        assert operation_match is not None
        uuid.UUID(operation_match.group(1))
        self.assertNotIn("同一客户提供的夏季午餐包", body)
        self.assertEqual(self.intake_list_calls, [])
        dependency_fields = {field.name for field in fields(CandidatePoolRouteDeps)}
        self.assertNotIn("wake_index", dependency_fields)
        self.assertNotIn("import_uploaded_candidates", dependency_fields)
        self.assertNotIn(f">{self.candidate['id']}<", body)

    def test_viewer_can_open_independent_pending_area_without_candidate_rows(self) -> None:
        self._login()

        response = self.client.get("/product-library/candidates/uploads")
        body = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertIn("待整理上传区", body)
        self.assertIn("同一客户提供的夏季午餐包", body)
        self.assertIn("待整理午餐包.png", body)
        self.assertIn(
            f'/product-library/candidates/uploads/{self.intake_item_id}/preview',
            body,
        )
        self.assertIn(
            f'/product-library/candidates/uploads/{self.intake_item_id}/thumbnail/gallery',
            body,
        )
        self.assertNotIn("保温午餐包", body)
        self.assertEqual(
            self.intake_list_calls,
            [
                {
                    "db_path": self.db_path,
                    "status": "pending",
                    "limit": 100,
                    "offset": 0,
                }
            ],
        )
        self.assertEqual(self.intake_stats_calls, [self.db_path])
        self.assertIn('id="candidate-upload-dialog"', body)
        self.assertIn('action="/product-library/candidates/upload"', body)
        self.assertIn('method="post"', body)
        self.assertIn('enctype="multipart/form-data"', body)
        self.assertIn('name="candidate_images"', body)
        self.assertIn("multiple", body)
        self.assertIn('name="candidate_note"', body)
        self.assertNotIn('name="grouping_mode"', body)
        self.assertIn(
            f'name="csrf_token" value="{self.csrf_token}"',
            body,
        )

    def test_anonymous_machine_header_cannot_bypass_login_or_upload(self) -> None:
        payload = self._png_bytes()
        headers = {"Authorization": "Bearer machine-token"}

        page = self.client.get(
            "/product-library/candidates/uploads", headers=headers
        )
        response = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "不能绕过登录",
                "operation_token": str(uuid.uuid4()),
                "candidate_images": (io.BytesIO(payload), "blocked.png"),
            },
            headers=headers,
            content_type="multipart/form-data",
        )

        self.assertEqual(page.status_code, 302)
        self.assertTrue(page.headers["Location"].endswith("/login"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/login"))
        self.assertEqual(self.upload_calls, [])

    def test_candidate_upload_requires_valid_csrf_before_service_call(self) -> None:
        self._login()
        payload = self._png_bytes()
        for token in (None, "forged-token", "x" * 513):
            with self.subTest(token=token):
                data: dict[str, object] = {
                    "candidate_note": "CSRF 验证",
                    "operation_token": str(uuid.uuid4()),
                    "candidate_images": (io.BytesIO(payload), "csrf.png"),
                }
                if token is not None:
                    data["csrf_token"] = token
                response = self.client.post(
                    "/product-library/candidates/upload",
                    data=data,
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.upload_calls, [])

    def test_candidate_upload_has_an_independent_request_size_limit(self) -> None:
        self._login()

        response = self.client.post(
            "/product-library/candidates/upload",
            data=b"",
            content_type="multipart/form-data; boundary=candidate-test-boundary",
            environ_overrides={
                "CONTENT_LENGTH": str(MAX_CANDIDATE_UPLOAD_REQUEST_BYTES + 1)
            },
        )

        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.upload_calls, [])

    def test_logged_in_viewer_uploads_note_and_images_to_intake_only(self) -> None:
        self._login()
        first_payload = self._png_bytes((24, 100, 140))
        second_payload = self._png_bytes((140, 100, 24))
        operation_token = str(uuid.uuid4())

        response = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "  同一客户的正面与侧面，稍后整体分类  ",
                "operation_token": operation_token,
                "candidate_images": [
                    (io.BytesIO(first_payload), "front.png"),
                    (io.BytesIO(second_payload), "side.png"),
                ],
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers["Location"].endswith("/product-library/candidates/uploads")
        )
        self.assertEqual(len(self.upload_calls), 1)
        call = self.upload_calls[0]
        self.assertEqual(call["filenames"], ["front.png", "side.png"])
        self.assertEqual(call["payloads"], [first_payload, second_payload])
        self.assertEqual(call["note"], "同一客户的正面与侧面，稍后整体分类")
        self.assertEqual(call["operation_token"], operation_token)
        self.assertEqual(call["db_path"], self.db_path)
        self.assertEqual(call["intake_root"], self.intake_root)
        self.assertEqual(call["user_id"], 7)
        self.assertTrue(callable(call["log_saved_upload"]))
        self.assertNotIn("grouping_mode", call)
        with self.client.session_transaction() as browser_session:
            messages = " ".join(
                message for _category, message in browser_session.get("_flashes") or []
            )
        self.assertIn("已暂存 2 张", messages)
        self.assertIn("待整体分类", messages)
        self.assertIn("尚未进入已分类候选库", messages)
        self.assertNotIn("新增候选", messages)

    def test_candidate_note_is_optional(self) -> None:
        self._login()

        response = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "",
                "operation_token": str(uuid.uuid4()),
                "candidate_images": (
                    io.BytesIO(self._png_bytes((40, 80, 120))),
                    "without-note.png",
                ),
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers["Location"].endswith(
                "/product-library/candidates/uploads"
            )
        )
        self.assertEqual(len(self.upload_calls), 1)
        self.assertEqual(self.upload_calls[0]["note"], "")

    def test_empty_invalid_metadata_and_failed_uploads_leave_intake_service_scoped(self) -> None:
        self._login()
        valid_token = str(uuid.uuid4())

        empty = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "有备注但无图片",
                "operation_token": valid_token,
            },
            content_type="multipart/form-data",
        )
        long_note = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "备" * 2001,
                "operation_token": str(uuid.uuid4()),
                "candidate_images": (
                    io.BytesIO(self._png_bytes((90, 60, 30))),
                    "long-note.png",
                ),
            },
            content_type="multipart/form-data",
        )
        invalid_token = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "操作编号错误",
                "operation_token": "not-a-uuid",
                "candidate_images": (
                    io.BytesIO(self._png_bytes((60, 90, 30))),
                    "invalid-token.png",
                ),
            },
            content_type="multipart/form-data",
        )
        self.upload_error = RuntimeError("forced candidate upload failure")
        failed = self.client.post(
            "/product-library/candidates/upload",
            data={
                "csrf_token": self.csrf_token,
                "candidate_note": "服务故障测试",
                "operation_token": str(uuid.uuid4()),
                "candidate_images": (
                    io.BytesIO(self._png_bytes((30, 60, 90))),
                    "service-error.png",
                ),
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(empty.status_code, 302)
        self.assertEqual(long_note.status_code, 302)
        self.assertEqual(invalid_token.status_code, 302)
        self.assertEqual(failed.status_code, 302)
        for response in (empty, long_note, invalid_token, failed):
            self.assertTrue(
                response.headers["Location"].endswith(
                    "/product-library/candidates/uploads"
                )
            )
        self.assertEqual(len(self.upload_calls), 1)
        self.assertEqual(self.upload_calls[0]["filenames"], ["service-error.png"])
        with self.client.session_transaction() as browser_session:
            messages = " ".join(
                message for _category, message in browser_session.get("_flashes") or []
            )
        self.assertIn("请先上传", messages)
        self.assertIn("备注", messages)
        self.assertIn("操作编号", messages)
        self.assertIn("上传失败", messages)

    def test_intake_preview_and_thumbnail_require_login_and_use_safe_headers(self) -> None:
        preview_url = (
            f"/product-library/candidates/uploads/{self.intake_item_id}/preview"
        )
        thumbnail_url = (
            f"/product-library/candidates/uploads/{self.intake_item_id}/thumbnail/gallery"
        )
        anonymous = self.app.test_client()
        denied = anonymous.get(
            preview_url,
            headers={"Authorization": "Bearer machine-token"},
        )
        self.assertEqual(denied.status_code, 302)
        self.assertTrue(denied.headers["Location"].endswith("/login"))

        self._login()
        preview = self.client.get(preview_url)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.mimetype, "image/png")
        self.assertEqual(preview.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(
            preview.headers["Cross-Origin-Resource-Policy"], "same-origin"
        )
        self.assertIn("sandbox", preview.headers["Content-Security-Policy"])
        self.assertTrue(preview.headers["Cache-Control"].startswith("private"))
        preview.close()

        thumbnail = self.client.get(thumbnail_url)
        self.assertEqual(thumbnail.status_code, 200)
        self.assertEqual(thumbnail.mimetype, "image/webp")
        self.assertEqual(thumbnail.headers["X-Content-Type-Options"], "nosniff")
        thumbnail.close()
        self.assertEqual(
            self.client.get(
                f"/product-library/candidates/uploads/{self.intake_item_id}/thumbnail/unknown"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/product-library/candidates/uploads/{uuid.uuid4()}/preview"
            ).status_code,
            404,
        )

    def test_filters_cover_category_tag_provenance_source_status_and_index(self) -> None:
        self._login()
        matched = self.client.get(
            "/product-library/candidates",
            query_string={
                "category_id": self.category["id"],
                "tag_type": "type",
                "tag_value": "保温午餐包",
                "tag_source": "ai",
                "source": "王文昭",
                "status": "active",
                "index_status": "pending",
            },
        )
        self.assertEqual(matched.status_code, 200)
        self.assertIn("保温午餐包", matched.get_data(as_text=True))

        missed = self.client.get(
            "/product-library/candidates",
            query_string={"source": "不存在的资料来源", "status": "active"},
        )
        self.assertEqual(missed.status_code, 200)
        self.assertIn("没有符合条件的候选素材", missed.get_data(as_text=True))

    def test_candidate_images_show_contact_badges_and_detail_keeps_source_path(self) -> None:
        self._login()
        gallery = self.client.get("/product-library/candidates")
        gallery_body = gallery.get_data(as_text=True)

        self.assertEqual(gallery.status_code, 200)
        self.assertIn('class="candidate-source-badge"', gallery_body)
        self.assertIn("来源：王文昭", gallery_body)
        self.assertIn(
            "来源：王文昭｜资料记录：王文昭整理/午餐包正面.png",
            gallery_body,
        )

        detail = self.client.get(
            f"/product-library/candidates/{self.candidate['id']}"
        )
        detail_body = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        self.assertIn("资料记录：王文昭整理/午餐包正面.png", detail_body)
        self.assertGreaterEqual(
            detail_body.count('class="candidate-source-badge"'), 2
        )

    def test_candidate_page_size_is_selectable_bounded_and_preserves_filters(self) -> None:
        for index in range(1, 40):
            self._create_candidate(
                color=(index, (index * 3) % 256, (index * 7) % 256)
            )
        self._login()

        response = self.client.get(
            "/product-library/candidates",
            query_string={
                "page_size": "12",
                "page": "2",
                "status": "active",
                "source": "王文昭",
            },
        )
        body = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body.count('class="candidate-gallery-card"'), 12)
        self.assertIn("显示第 13–24 组，共 40 组", body)
        self.assertIn('name="page_size" aria-label="每页显示数量"', body)
        self.assertIn('<option value="12" selected>12 组/页</option>', body)
        self.assertIn('<option value="144" >144 组/页</option>', body)
        self.assertIn('name="source" value="王文昭"', body)
        self.assertIn("page_size=12", body)
        self.assertIn("page=3", body)
        self.assertIn('name="page" value="2" min="1" max="4"', body)
        self.assertIn('aria-label="跳转页码"', body)
        self.assertIn('/ 共 4 页', body)
        self.assertIn('name="page_size" value="12"', body)
        self.assertIn('type="submit">跳转</button>', body)

        out_of_range = self.client.get(
            "/product-library/candidates?page_size=12&page=999"
        )
        out_of_range_body = out_of_range.get_data(as_text=True)
        self.assertEqual(out_of_range_body.count('class="candidate-gallery-card"'), 4)
        self.assertIn("显示第 37–40 组，共 40 组", out_of_range_body)
        self.assertIn('name="page" value="4" min="1" max="4"', out_of_range_body)

        invalid = self.client.get(
            "/product-library/candidates?page_size=1000&page=1"
        )
        invalid_body = invalid.get_data(as_text=True)
        self.assertEqual(invalid_body.count('class="candidate-gallery-card"'), 36)
        self.assertIn('<option value="36" selected>36 组/页</option>', invalid_body)
        self.assertIn("page_size=36", invalid_body)

    def test_detail_preview_and_thumbnail_use_membership_gate_and_safe_headers(self) -> None:
        self._login()
        candidate_id = self.candidate["id"]
        asset_id = int(self.asset["id"])
        detail = self.client.get(f"/product-library/candidates/{candidate_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("品类来源", detail.get_data(as_text=True))

        preview = self.client.get(
            f"/product-library/candidates/{candidate_id}/assets/{asset_id}/preview"
        )
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.mimetype, "image/png")
        self.assertEqual(preview.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(preview.headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertIn("sandbox", preview.headers["Content-Security-Policy"])
        self.assertTrue(preview.headers["Cache-Control"].startswith("private"))
        preview.close()

        thumbnail = self.client.get(
            f"/product-library/candidates/{candidate_id}/assets/{asset_id}/thumbnail/gallery"
        )
        self.assertEqual(thumbnail.status_code, 200)
        self.assertEqual(thumbnail.mimetype, "image/webp")
        self.assertEqual(thumbnail.headers["X-Content-Type-Options"], "nosniff")
        thumbnail.close()

        other, _other_asset = self._create_candidate(color=(181, 78, 64))
        crossed = self.client.get(
            f"/product-library/candidates/{other['id']}/assets/{asset_id}/preview"
        )
        self.assertEqual(crossed.status_code, 404)

    def test_changed_or_linked_asset_fails_path_gate(self) -> None:
        self._login()
        candidate_id = self.candidate["id"]
        asset_id = int(self.asset["id"])
        detail = get_candidate_item(self.db_path, candidate_id)
        asset_path = self.asset_root / detail["assets"][0]["stored_relpath"]
        asset_path.write_bytes(asset_path.read_bytes() + b"changed")
        response = self.client.get(
            f"/product-library/candidates/{candidate_id}/assets/{asset_id}/preview"
        )
        self.assertEqual(response.status_code, 404)

    def test_viewer_and_machine_header_cannot_reach_write_routes(self) -> None:
        self._login()
        candidate_id = self.candidate["id"]
        response = self.client.post(
            f"/product-library/candidates/{candidate_id}/archive",
            data={"action": "archive"},
            headers={"Authorization": "Bearer machine-token"},
        )
        self.assertEqual(response.status_code, 403)
        current = get_candidate_item(self.db_path, candidate_id)
        self.assertEqual(current["status"], "active")

    def test_editor_write_routes_require_valid_csrf_token(self) -> None:
        self.editor_allowed = True
        self._login()
        candidate_id = self.candidate["id"]
        detail = self.client.get(f"/product-library/candidates/{candidate_id}")
        self.assertIn(
            f'name="csrf_token" value="{self.csrf_token}"',
            detail.get_data(as_text=True),
        )

        missing = self.client.post(
            f"/product-library/candidates/{candidate_id}/archive",
            data={"action": "archive"},
        )
        forged = self.client.post(
            f"/product-library/candidates/{candidate_id}/archive",
            data={"csrf_token": "forged-token", "action": "archive"},
        )
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(forged.status_code, 403)
        self.assertEqual(get_candidate_item(self.db_path, candidate_id)["status"], "active")

        valid = self.client.post(
            f"/product-library/candidates/{candidate_id}/archive",
            data=self._form(action="archive"),
        )
        self.assertEqual(valid.status_code, 302)
        self.assertEqual(get_candidate_item(self.db_path, candidate_id)["status"], "archived")

    def test_editor_can_set_category_review_revise_and_archive(self) -> None:
        self.editor_allowed = True
        self._login()
        candidate_id = self.candidate["id"]
        category_response = self.client.post(
            f"/product-library/candidates/{candidate_id}/category",
            data=self._form(category_id=self.category["id"]),
        )
        self.assertEqual(category_response.status_code, 302)
        current = get_candidate_item(self.db_path, candidate_id)
        self.assertEqual(current["category_source"], "manual")

        reject_response = self.client.post(
            f"/product-library/candidates/{candidate_id}/tags/decision",
            data=self._form(
                tag_type="type",
                tag_value="保温午餐包",
                decision="rejected",
            ),
        )
        self.assertEqual(reject_response.status_code, 302)
        current = get_candidate_item(self.db_path, candidate_id)
        manual = next(tag for tag in current["all_tags"] if tag["source"] == "manual")
        self.assertEqual(manual["decision"], "rejected")

        revise_response = self.client.post(
            f"/product-library/candidates/{candidate_id}/tags/{manual['id']}/revise",
            data=self._form(
                decision="accepted", confidence="0.9", reason="人工复核图片"
            ),
        )
        self.assertEqual(revise_response.status_code, 302)
        current = get_candidate_item(self.db_path, candidate_id)
        revised = next(tag for tag in current["all_tags"] if tag["source"] == "manual")
        self.assertEqual(revised["decision"], "accepted")
        self.assertEqual(revised["confidence"], 0.9)
        self.assertEqual(
            len(list_manual_candidate_tag_history(self.db_path, candidate_id=candidate_id)),
            1,
        )

        archived = self.client.post(
            f"/product-library/candidates/{candidate_id}/archive",
            data=self._form(action="archive"),
        )
        self.assertEqual(archived.status_code, 302)
        self.assertEqual(get_candidate_item(self.db_path, candidate_id)["status"], "archived")
        archived_detail = self.client.get(f"/product-library/candidates/{candidate_id}")
        archived_body = archived_detail.get_data(as_text=True)
        self.assertNotIn("candidate-create-product-form", archived_body)
        self.assertIn("恢复为可匹配后才能创建正式产品", archived_body)
        archived_create = self.client.post(
            f"/product-library/candidates/{candidate_id}/create-product",
            data=self._form(
                keycode="ARCHIVED-SHOULD-NOT-CREATE",
                lifecycle_status="sampling",
                category_id=self.category["id"],
                name_zh="归档素材产品",
            ),
        )
        self.assertEqual(archived_create.status_code, 409)
        self.assertEqual(self.created_product_calls, [])
        restored = self.client.post(
            f"/product-library/candidates/{candidate_id}/archive",
            data=self._form(action="restore"),
        )
        self.assertEqual(restored.status_code, 302)
        self.assertEqual(get_candidate_item(self.db_path, candidate_id)["status"], "active")

    def test_promoted_candidate_hides_status_actions_and_rejects_direct_posts(self) -> None:
        self.editor_allowed = True
        self._login()
        candidate_id = self.candidate["id"]
        product, _created = upsert_product(
            self.db_path,
            keycode="PROMOTED-ROUTE-001",
            name_zh="已转正式产品",
            lifecycle_status="sampling",
        )
        link_candidate_to_product(
            self.db_path,
            candidate_id=candidate_id,
            product_id=int(product["id"]),
            created_by_user_id=7,
        )

        detail = self.client.get(f"/product-library/candidates/{candidate_id}")
        body = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        self.assertIn("状态固定且不能归档或恢复", body)
        self.assertNotIn('name="action" value="archive"', body)
        self.assertNotIn('name="action" value="restore"', body)
        self.assertNotIn("candidate-create-product-form", body)
        self.assertIn("已经转为正式产品，不能重复创建", body)

        for action in ("archive", "restore"):
            with self.subTest(action=action):
                response = self.client.post(
                    f"/product-library/candidates/{candidate_id}/archive",
                    data=self._form(action=action),
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(
                    get_candidate_item(self.db_path, candidate_id)["status"],
                    "promoted",
                )
        create_response = self.client.post(
            f"/product-library/candidates/{candidate_id}/create-product",
            data=self._form(
                keycode="PROMOTED-SHOULD-NOT-CREATE",
                lifecycle_status="sampling",
                category_id=self.category["id"],
                name_zh="重复产品",
            ),
        )
        self.assertEqual(create_response.status_code, 409)
        self.assertEqual(self.created_product_calls, [])

    def test_create_product_endpoint_is_only_an_injected_hook(self) -> None:
        self.editor_allowed = True
        self._login()
        candidate_id = self.candidate["id"]
        response = self.client.post(
            f"/product-library/candidates/{candidate_id}/create-product",
            data=self._form(
                keycode="SAMPLE-001",
                lifecycle_status="sampling",
                category_id=self.category["id"],
                name_zh="测试产品",
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.created_product_calls), 1)
        call = self.created_product_calls[0]
        self.assertEqual(call["candidate_id"], candidate_id)
        self.assertEqual(call["product_fields"]["keycode"], "SAMPLE-001")
        self.assertEqual(get_candidate_item(self.db_path, candidate_id)["status"], "active")

        unavailable_app = self._build_app(create_hook=None)
        unavailable_client = unavailable_app.test_client()
        self._login(unavailable_client)
        unavailable = unavailable_client.post(
            f"/product-library/candidates/{candidate_id}/create-product",
            data=self._form(
                keycode="SHOULD-NOT-CREATE", lifecycle_status="sampling"
            ),
        )
        self.assertEqual(unavailable.status_code, 302)
        with unavailable_client.session_transaction() as browser_session:
            flashes = browser_session.get("_flashes") or []
        self.assertTrue(any("尚未接通" in message for _category, message in flashes))
        self.assertEqual(len(self.created_product_calls), 1)

    def test_create_product_endpoint_requires_name_and_valid_category(self) -> None:
        self.editor_allowed = True
        self._login()
        candidate_id = self.candidate["id"]
        invalid_payloads = (
            {
                "keycode": "MISSING-NAME",
                "lifecycle_status": "sampling",
                "category_id": self.category["id"],
                "name_zh": "",
            },
            {
                "keycode": "MISSING-CATEGORY",
                "lifecycle_status": "sampling",
                "name_zh": "测试产品",
            },
            {
                "keycode": "UNKNOWN-CATEGORY",
                "lifecycle_status": "sampling",
                "category_id": "999999",
                "name_zh": "测试产品",
            },
        )
        for payload in invalid_payloads:
            with self.subTest(keycode=payload["keycode"]):
                response = self.client.post(
                    f"/product-library/candidates/{candidate_id}/create-product",
                    data=self._form(**payload),
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.created_product_calls, [])
                self.assertEqual(
                    get_candidate_item(self.db_path, candidate_id)["status"],
                    "active",
                )
        with self.client.session_transaction() as browser_session:
            messages = [message for _category, message in browser_session.get("_flashes") or []]
        self.assertTrue(any("中文品名" in message for message in messages))
        self.assertTrue(any("必须选择产品品类" in message for message in messages))
        self.assertTrue(any("有效的产品品类" in message for message in messages))


if __name__ == "__main__":
    unittest.main()
