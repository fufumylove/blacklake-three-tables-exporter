from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from flask import Flask, redirect, session, url_for
from PIL import Image

import portal_tools.product_matcher.selection_report_store as selection_report_store_module
from portal_tools.product_library.candidate_store import (
    add_candidate_asset,
    add_candidate_source,
    add_candidate_tag,
    create_candidate_blob,
    create_candidate_item,
    ensure_candidate_store,
)
from portal_tools.product_matcher.selection_report_routes import (
    SelectionReportRouteDeps,
    register_selection_report_routes,
)
from portal_tools.product_matcher.selection_report_store import (
    SelectionReportError,
    canonical_selection_report_bytes,
    load_selection_report,
    normalize_selection_report,
    write_selection_report,
)
from portal_tools.product_matcher.selection_report_view_model import (
    SelectionReportViewModelDeps,
    build_selection_report_detail_view_model,
)
from product_library_store import (
    add_asset,
    create_category,
    ensure_store,
    soft_delete_product,
    upsert_product,
)


class ProductMatcherSelectionReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.report_root = self.root / "reports"
        self.reference_source_root = self.root / "reference-source"
        self.reference_source_root.mkdir()
        self.reference_path = self.reference_source_root / "pastel-picnic.png"
        Image.new("RGB", (32, 20), (157, 203, 223)).save(
            self.reference_path,
            format="PNG",
        )
        self.reference_payload = self.reference_path.read_bytes()
        self.db_path = self.root / "product_library.db"
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)
        category = create_category(self.db_path, name="午餐包", user_id=1)
        payload = b"candidate-image-payload"
        digest = hashlib.sha256(payload).hexdigest()
        create_candidate_blob(
            self.db_path,
            sha256=digest,
            stored_relpath=f"candidate_pool/blobs/{digest[:2]}/{digest}.png",
            mimetype="image/png",
            size_bytes=len(payload),
            width=24,
            height=18,
        )
        candidate = create_candidate_item(
            self.db_path,
            content_hash=digest,
            category_id=category["id"],
            category_source="ai",
            grouping_kind="single",
        )
        asset = add_candidate_asset(
            self.db_path,
            candidate_id=candidate["id"],
            blob_sha256=digest,
            asset_role="primary",
            original_name="candidate.png",
        )
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="pattern",
            tag_value="格纹",
            source="ai",
            decision="accepted",
        )
        add_candidate_source(
            self.db_path,
            candidate_id=candidate["id"],
            source_type="loose",
            source_ref="李锟-过往样品合集.xlsx/Sheet1-R02-image1.png",
            original_name="image1.png",
        )
        self.candidate_id = str(candidate["id"])
        self.asset_id = int(asset["id"])
        self.report = self._report()
        self.app = self._build_app()
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _report(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "report_id": "summer-28-test",
            "title": "Summer 28 趋势选品推荐",
            "subtitle": "D40 Deep Dive",
            "summary": "从候选素材库中完成的人工视觉复核。",
            "created_at": "2026-08-20T09:00:00+08:00",
            "selection_method": "manual_visual_review",
            "source_document": {
                "name": "Summer 28- D40 Deep dive V2.pdf",
                "sha256": "a" * 64,
                "page_count": 16,
            },
            "confirmed_signals": {
                "target_categories": ["杯子", "饭盒", "午餐包"],
                "colors": ["浅蓝", "黄油黄"],
                "materials": ["藤编"],
                "forms": ["异形"],
                "patterns": ["格纹"],
                "style_moods": ["Natural"],
                "functional_features": ["保温"],
                "use_scenarios": ["野餐"],
                "target_audiences": ["年轻家庭"],
                "negative_constraints": ["灰纹大理石"],
                "evidence": [{"page": 10, "region": "整页", "signal": "粉彩野餐"}],
                "confidence": 0.92,
                "uncertainties": [],
                "summary": "粉彩、格纹、异形和户外野餐为主要方向。",
            },
            "trend_filters": ["条纹 / 格纹", "藤编 / 户外"],
            "items": [
                {
                    "candidate_id": self.candidate_id,
                    "position": "A01",
                    "priority": "A",
                    "display_label": "浅蓝格纹午餐包",
                    "category_hint": "午餐包",
                    "evidence_pages": [10, 12, 14],
                    "trend_keys": ["条纹 / 格纹", "藤编 / 户外"],
                    "tags": ["浅蓝", "格纹"],
                    "reasons": ["浅蓝格纹直接连接粉彩野餐概念。", "午餐包品类与户外场景一致。"],
                    "differences": ["保温时长和内衬材料仍需确认。"],
                }
            ],
        }

    def _build_app(self) -> Flask:
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        app.config.update(TESTING=True, SECRET_KEY="selection-report-test")

        @app.before_request
        def require_login():
            if not session.get("user_id"):
                return redirect("/login")
            return None

        app.add_url_rule("/", endpoint="index", view_func=lambda: "index")
        app.add_url_rule("/login", endpoint="login", view_func=lambda: "login")
        app.add_url_rule("/favicon.ico", endpoint="favicon", view_func=lambda: "favicon")
        app.add_url_rule("/product-library", endpoint="product_library_home", view_func=lambda: "products")
        app.add_url_rule("/product-library/candidates", endpoint="candidate_pool_home", view_func=lambda: "candidates")
        app.add_url_rule(
            "/product-library/candidates/<uuid:candidate_id>",
            endpoint="candidate_pool_detail",
            view_func=lambda candidate_id: str(candidate_id),
        )
        for endpoint in (
            "candidate_pool_set_category",
            "candidate_pool_tag_decision",
            "candidate_pool_archive",
            "candidate_pool_create_product",
        ):
            app.add_url_rule(
                f"/_test/{endpoint}/<uuid:candidate_id>",
                endpoint=endpoint,
                view_func=lambda candidate_id, _endpoint=endpoint: _endpoint,
            )
        app.add_url_rule(
            "/_test/candidate-tag/<uuid:candidate_id>/<int:tag_id>",
            endpoint="candidate_pool_revise_tag",
            view_func=lambda candidate_id, tag_id: f"{candidate_id}:{tag_id}",
        )
        app.add_url_rule(
            "/product-library/candidates/<uuid:candidate_id>/assets/<int:asset_id>/preview",
            endpoint="candidate_pool_asset_preview",
            view_func=lambda candidate_id, asset_id: f"{candidate_id}:{asset_id}",
        )
        app.add_url_rule(
            "/product-library/candidates/<uuid:candidate_id>/assets/<int:asset_id>/thumbnail/<variant>",
            endpoint="candidate_pool_asset_thumbnail",
            view_func=lambda candidate_id, asset_id, variant: f"{candidate_id}:{asset_id}:{variant}",
        )
        app.add_url_rule(
            "/product-library/assets/<int:asset_id>/preview",
            endpoint="preview_product_library_asset",
            view_func=lambda asset_id: f"preview:{asset_id}",
        )
        app.add_url_rule(
            "/product-library/assets/<int:asset_id>/thumbnail/<variant>",
            endpoint="thumbnail_product_library_asset",
            view_func=lambda asset_id, variant: f"thumbnail:{asset_id}:{variant}",
        )
        register_selection_report_routes(
            app,
            SelectionReportRouteDeps(
                report_root=lambda: self.report_root,
                product_db_path=lambda: self.db_path,
                page_context=lambda: {
                    "company_name": "阿拉秀",
                    "portal_title": "工具站",
                    "current_user": {"id": 1},
                },
            ),
        )
        return app

    def _report_with_comparison(self) -> dict[str, object]:
        report = self._report()
        report["comparison_groups"] = [
            {
                "comparison_id": "pastel-picnic",
                "title": "粉彩野餐与浅蓝格纹午餐包",
                "summary": "把客户第 10 页的粉彩野餐情绪与候选素材并排核对。",
                "pages": [10, 12],
                "trend_keys": ["条纹 / 格纹", "藤编 / 户外"],
                "candidate_ids": [self.candidate_id],
                "reference": {
                    "filename": self.reference_path.name,
                    "sha256": hashlib.sha256(self.reference_payload).hexdigest(),
                    "size_bytes": len(self.reference_payload),
                    "width": 32,
                    "height": 20,
                },
            }
        ]
        return report

    def _installed_reference_path(self, saved: dict[str, object]) -> Path:
        return (
            self.report_root
            / "_references"
            / str(saved["report_id"])
            / str(saved["sha256"])
            / "pastel-picnic.png"
        )

    def _login(self) -> None:
        with self.client.session_transaction() as browser_session:
            browser_session["user_id"] = 1

    def test_write_load_and_idempotent_replay(self) -> None:
        first = write_selection_report(self.report_root, self.report)
        second = write_selection_report(self.report_root, self.report)
        self.assertEqual(first["status"], "written")
        self.assertEqual(second["status"], "idempotent_replay")
        loaded = load_selection_report(self.report_root, "summer-28-test")
        self.assertEqual(loaded["items"][0]["candidate_id"], self.candidate_id)
        self.assertEqual(self.report_root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.report_root / "summer-28-test.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            (self.report_root / ".selection-report.lock").stat().st_mode & 0o777,
            0o600,
        )

    def test_v1_canonical_bytes_remain_candidate_only(self) -> None:
        expected = copy.deepcopy(self.report)
        expected["comparison_groups"] = []
        expected_bytes = json.dumps(
            expected,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        self.assertEqual(canonical_selection_report_bytes(self.report), expected_bytes)

    def test_v2_mixed_report_projects_live_formal_products_and_filters_sources(self) -> None:
        category = create_category(self.db_path, name="杯子", user_id=1)
        sampling, _ = upsert_product(
            self.db_path,
            keycode="OFFICIAL-SAMPLING",
            name_zh="正式渐变杯",
            name_en="Official Ombre Cup",
            material="Tritan",
            price="12.50",
            lifecycle_status="sampling",
            category_id=category["id"],
            category_source="manual",
            user_id=1,
        )
        sampling_asset = add_asset(
            self.db_path,
            product_id=int(sampling["id"]),
            asset_type="image",
            original_name="official.png",
            stored_relpath="test/official.png",
            mimetype="image/png",
            size_bytes=10,
            sha256="b" * 64,
            uploaded_by_user_id=1,
        )
        shipped, _ = upsert_product(
            self.db_path,
            keycode="OFFICIAL-SHIPPED",
            name_zh="正式野餐杯",
            lifecycle_status="shipped",
            category_id=category["id"],
            category_source="manual",
            user_id=1,
        )
        inactive, _ = upsert_product(
            self.db_path,
            keycode="OFFICIAL-INACTIVE",
            name_zh="不应展示的停用产品名",
            lifecycle_status="sampling",
            category_id=category["id"],
            category_source="manual",
            user_id=1,
        )
        soft_delete_product(self.db_path, int(inactive["id"]), user_id=1)

        report = self._report()
        report["schema_version"] = 2
        report["report_id"] = "summer-28-mixed"
        report["items"] = [
            {
                "entity_kind": "product",
                "entity_id": str(sampling["id"]),
                "position": "A01",
                "priority": "A",
                "display_label": "渐变杯方向",
                "category_hint": "杯子",
                "evidence_pages": [14],
                "trend_keys": ["条纹 / 格纹"],
                "tags": ["渐变"],
                "reasons": ["正式产品造型对应趋势。", "当前阶段允许向客户推荐。"],
                "differences": [],
            },
            {
                "entity_kind": "product",
                "entity_id": str(shipped["id"]),
                "position": "A02",
                "priority": "A",
                "display_label": "野餐杯方向",
                "category_hint": "杯子",
                "evidence_pages": [10],
                "trend_keys": ["藤编 / 户外"],
                "tags": ["户外"],
                "reasons": ["已出货产品具备正式资料。", "使用场景对应户外野餐。"],
                "differences": [],
            },
            {
                "entity_kind": "candidate_item",
                "entity_id": self.candidate_id,
                "position": "B03",
                "priority": "B",
                "display_label": "浅蓝格纹午餐包",
                "category_hint": "午餐包",
                "evidence_pages": [10, 12],
                "trend_keys": ["条纹 / 格纹"],
                "tags": ["浅蓝"],
                "reasons": ["颜色对应粉彩趋势。", "格纹对应野餐场景。"],
                "differences": [],
            },
            {
                "entity_kind": "product",
                "entity_id": str(inactive["id"]),
                "position": "B04",
                "priority": "B",
                "display_label": "停用产品占位",
                "category_hint": "杯子",
                "evidence_pages": [14],
                "trend_keys": ["条纹 / 格纹"],
                "tags": [],
                "reasons": ["历史上曾对应趋势。", "当前状态必须实时复核。"],
                "differences": [],
            },
        ]
        report["comparison_groups"] = []
        normalized = normalize_selection_report(report)
        self.assertEqual(normalized["items"][0]["entity_id"], str(sampling["id"]))
        self.assertNotIn("candidate_id", normalized["items"][0])
        write_selection_report(self.report_root, report)
        with self.app.test_request_context(
            "/product-library/trend-reports/summer-28-mixed"
        ):
            view_model = build_selection_report_detail_view_model(
                SelectionReportViewModelDeps(
                    report_root=lambda: self.report_root,
                    product_db_path=lambda: self.db_path,
                ),
                "summer-28-mixed",
            )
        self.assertIsNotNone(view_model)
        projected_sampling = next(
            item
            for item in view_model["items"]
            if item["entity_id"] == str(sampling["id"])
        )
        self.assertNotIn("price", projected_sampling)
        self.assertEqual(
            projected_sampling["detail_route"],
            "/product-library?q=OFFICIAL-SAMPLING&view=gallery",
        )
        self.assertNotIn("category=", projected_sampling["detail_route"])
        self._login()

        response = self.client.get("/product-library/trend-reports/summer-28-mixed")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("正式渐变杯", body)
        self.assertIn("Official Ombre Cup", body)
        self.assertIn("OFFICIAL-SAMPLING", body)
        self.assertNotIn("12.50", body)
        self.assertNotIn("售价", body)
        self.assertIn("打样中", body)
        self.assertIn("正式野餐杯", body)
        self.assertIn("已出货", body)
        self.assertIn("浅蓝格纹午餐包", body)
        self.assertIn(f"/product-library/assets/{sampling_asset['id']}/thumbnail/gallery", body)
        self.assertNotIn("不应展示的停用产品名", body)
        self.assertIn("产品暂不可用", body)

        formal_only = self.client.get(
            "/product-library/trend-reports/summer-28-mixed?source=product"
        ).get_data(as_text=True)
        self.assertIn("正式渐变杯", formal_only)
        self.assertNotIn("浅蓝格纹午餐包", formal_only)
        candidate_only = self.client.get(
            "/product-library/trend-reports/summer-28-mixed?source=candidate_item"
        ).get_data(as_text=True)
        self.assertIn("浅蓝格纹午餐包", candidate_only)
        self.assertNotIn("正式渐变杯", candidate_only)

    def test_detail_projection_has_three_batch_calls_for_200_items(self) -> None:
        report = self._report()
        report["schema_version"] = 2
        report["report_id"] = "summer-28-query-budget"
        report["items"] = [
            {
                "entity_kind": "product",
                "entity_id": str(index),
                "position": f"P{index:03d}",
                "priority": "A",
                "display_label": f"正式产品 {index}",
                "category_hint": "杯子",
                "evidence_pages": [10],
                "trend_keys": ["条纹 / 格纹"],
                "tags": [],
                "reasons": ["对应确认趋势。", "当前生命周期允许推荐。"],
                "differences": [],
            }
            for index in range(1, 101)
        ] + [
            {
                "entity_kind": "candidate_item",
                "entity_id": str(uuid.UUID(int=index)),
                "position": f"C{index:03d}",
                "priority": "B",
                "display_label": f"候选素材 {index}",
                "category_hint": "午餐包",
                "evidence_pages": [10],
                "trend_keys": ["条纹 / 格纹"],
                "tags": [],
                "reasons": ["对应确认趋势。", "候选素材需继续复核。"],
                "differences": [],
            }
            for index in range(101, 201)
        ]
        report["comparison_groups"] = []
        write_selection_report(self.report_root, report)

        calls: list[tuple[str, list[object]]] = []

        def get_candidates(_db_path, candidate_ids):
            values = list(candidate_ids)
            calls.append(("candidates", values))
            return {
                str(candidate_id): {
                    "id": str(candidate_id),
                    "status": "active",
                    "category_name": "午餐包",
                    "assets": [],
                    "sources": [],
                    "tags": [],
                    "all_tags": [],
                    "product_links": [],
                }
                for candidate_id in values
            }

        def get_products(_db_path, product_ids):
            values = list(product_ids)
            calls.append(("products", values))
            return {
                int(product_id): {
                    "id": int(product_id),
                    "keycode": f"P-{int(product_id):03d}",
                    "name_zh": f"正式产品 {int(product_id)}",
                    "lifecycle_status": "sampling",
                    "is_active": True,
                }
                for product_id in values
            }

        def list_product_assets(_db_path, product_ids):
            values = list(product_ids)
            calls.append(("assets", values))
            return {int(product_id): [] for product_id in values}

        with self.app.test_request_context(
            "/product-library/trend-reports/summer-28-query-budget"
        ):
            view_model = build_selection_report_detail_view_model(
                SelectionReportViewModelDeps(
                    report_root=lambda: self.report_root,
                    product_db_path=lambda: self.db_path,
                    get_candidates=get_candidates,
                    get_products=get_products,
                    list_product_assets=list_product_assets,
                ),
                "summer-28-query-budget",
            )

        self.assertIsNotNone(view_model)
        self.assertEqual(len(view_model["items"]), 200)
        self.assertEqual([name for name, _values in calls], ["candidates", "products", "assets"])
        self.assertEqual([len(values) for _name, values in calls], [100, 100, 100])

    def test_matcher_v3_detail_exposes_denominator_provenance_and_scores(self) -> None:
        report = self._report()
        report["schema_version"] = 3
        report["selection_method"] = "matcher_assisted_manual_review"
        report["items"][0].pop("candidate_id")
        report["items"][0].update(
            {
                "entity_kind": "candidate_item",
                "entity_id": self.candidate_id,
                "match_ref": {
                    "rank": 7,
                    "score": 0.86,
                    "semantic_score": 0.91,
                    "attribute_score": 0.82,
                    "category_score": 0.75,
                    "lexical_score": 0.63,
                },
            }
        )
        report["matcher_provenance"] = {
            "case_id": "summer-28-case",
            "case_source_sha256": "a" * 64,
            "vision_model": "vision-model-v1",
            "embedding_model": "embedding-model-v1",
            "index_version": "index-v1",
            "match_digest": "b" * 64,
            "eligible_totals": {
                "candidate_item": 2613,
                "sampling": 238,
                "shipped": 1735,
                "total": 4586,
            },
            "match_total": 20,
            "selection_policy": "先按统一得分排序，再逐项人工视觉复核。",
            "reviewer": "选品组",
            "reviewed_at": "2026-08-20T21:00:00+08:00",
        }
        with self.assertRaisesRegex(SelectionReportError, "pre_write_guard"):
            write_selection_report(self.report_root, report)
        write_selection_report(
            self.report_root,
            report,
            pre_write_guard=lambda _report: nullcontext({"status": "verified"}),
        )
        self._login()

        body = self.client.get(
            "/product-library/trend-reports/summer-28-test"
        ).get_data(as_text=True)

        self.assertIn("全库匹配后人工复核", body)
        self.assertIn("4,586", body)
        self.assertIn("候选 2613 · 打样中 238 · 已出货 1735", body)
        self.assertIn("summer-28-case", body)
        self.assertIn("vision-model-v1", body)
        self.assertIn("#7 / 20", body)
        self.assertIn("综合 86%", body)
        self.assertIn("语义 91% · 属性 82% · 品类 75% · 文字 63%", body)

    def test_manual_v4_detail_exposes_codex_coverage_without_matcher_scores(self) -> None:
        report = self._report()
        report["schema_version"] = 4
        report["selection_method"] = "codex_conversation_full_library_visual_review"
        report["items"][0].pop("candidate_id")
        report["items"][0].update(
            {
                "entity_kind": "candidate_item",
                "entity_id": self.candidate_id,
                "position": "C01",
                "priority": "C",
                "review_ref": {
                    "ledger_record_sha256": "c" * 64,
                    "eligible_image_total": 1,
                    "reviewed_image_total": 1,
                    "unreadable_image_total": 0,
                    "missing_image_total": 0,
                    "coverage_status": "complete",
                },
            }
        )
        evidence_payload = json.dumps(
            {"note": "template-only-v4-evidence", "schema_version": 1},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        report["manual_review_provenance"] = {
            "review_run_id": str(uuid.uuid4()),
            "thread_ref": "summer28-codex-thread",
            "source_sha256": "a" * 64,
            "reviewer": "OpenAI Codex conversation",
            "reviewed_at": "2026-08-21T10:00:00+08:00",
            "selection_policy": "同一 rubric 逐实体审阅全部当前图片。",
            "analysis_engine": "codex_conversation",
            "external_ai_used": False,
            "embedding_used": False,
            "rubric_version": "summer28-visual-rubric-v1",
            "rubric_sha256": "d" * 64,
            "library_manifest_sha256": "e" * 64,
            "image_manifest_sha256": "f" * 64,
            "review_ledger_sha256": "1" * 64,
            "evidence_package_sha256": hashlib.sha256(evidence_payload).hexdigest(),
            "eligible_totals": {
                "candidate_item": 1,
                "sampling": 0,
                "shipped": 0,
                "total": 1,
            },
            "reviewed_totals": {
                "candidate_item": 1,
                "sampling": 0,
                "shipped": 0,
                "total": 1,
            },
            "image_totals": {
                "eligible": 1,
                "reviewed": 1,
                "unreadable": 0,
                "missing": 0,
                "entities_without_images": 0,
            },
            "selected_total": 1,
            "coverage_status": "complete",
            "legacy_context_policy": "reference_only_not_used_for_conclusions",
        }
        capacity_report = copy.deepcopy(report)
        capacity_report["items"] = []
        for index in range(69):
            item = copy.deepcopy(report["items"][0])
            priority = ("A", "B", "C")[index % 3]
            item.update(
                {
                    "entity_kind": "product",
                    "entity_id": str(index + 1),
                    "position": f"{priority}{index + 1:02d}",
                    "priority": priority,
                }
            )
            item["review_ref"]["ledger_record_sha256"] = hashlib.sha256(
                f"ledger-{index}".encode("utf-8")
            ).hexdigest()
            capacity_report["items"].append(item)
        capacity_report["manual_review_provenance"].update(
            {
                "eligible_totals": {
                    "candidate_item": 0,
                    "sampling": 69,
                    "shipped": 0,
                    "total": 69,
                },
                "reviewed_totals": {
                    "candidate_item": 0,
                    "sampling": 69,
                    "shipped": 0,
                    "total": 69,
                },
                "image_totals": {
                    "eligible": 69,
                    "reviewed": 69,
                    "unreadable": 0,
                    "missing": 0,
                    "entities_without_images": 0,
                },
                "selected_total": 69,
            }
        )
        comparison = copy.deepcopy(
            self._report_with_comparison()["comparison_groups"][0]
        )
        comparison.pop("candidate_ids")
        comparison["item_positions"] = [
            item["position"] for item in capacity_report["items"][:10]
        ]
        capacity_report["comparison_groups"] = [comparison]
        normalized_capacity = normalize_selection_report(capacity_report)
        self.assertEqual(len(normalized_capacity["items"]), 69)
        self.assertEqual(
            len(normalized_capacity["comparison_groups"][0]["item_positions"]),
            10,
        )
        self.assertEqual(
            sum(1 for item in normalized_capacity["items"] if item["priority"] == "C"),
            23,
        )
        oversized_manual_group = copy.deepcopy(capacity_report)
        oversized_manual_group["comparison_groups"][0]["item_positions"] = [
            item["position"] for item in capacity_report["items"][:11]
        ]
        with self.assertRaisesRegex(SelectionReportError, "1 到 10"):
            normalize_selection_report(oversized_manual_group)

        legacy_positions = {f"A{index:02d}" for index in range(1, 10)}
        legacy_mixed_group = copy.deepcopy(comparison)
        legacy_mixed_group["item_positions"] = sorted(legacy_positions)
        with self.assertRaisesRegex(SelectionReportError, "1 到 8"):
            selection_report_store_module._mixed_comparison_group(
                legacy_mixed_group,
                index=0,
                page_count=16,
                supported_trends=set(report["trend_filters"]),
                supported_positions={value.casefold() for value in legacy_positions},
            )

        legacy_candidate_ids = [str(uuid.uuid4()) for _ in range(9)]
        legacy_v1_group = copy.deepcopy(
            self._report_with_comparison()["comparison_groups"][0]
        )
        legacy_v1_group["candidate_ids"] = legacy_candidate_ids
        with self.assertRaisesRegex(SelectionReportError, "1 到 8"):
            selection_report_store_module._comparison_group(
                legacy_v1_group,
                index=0,
                page_count=16,
                supported_trends=set(report["trend_filters"]),
                supported_candidate_ids=set(legacy_candidate_ids),
            )
        write_selection_report(
            self.report_root,
            report,
            manual_evidence_payload=evidence_payload,
            pre_write_guard=lambda _report: nullcontext({"status": "verified"}),
        )
        self._login()

        body = self.client.get(
            "/product-library/trend-reports/summer-28-test"
        ).get_data(as_text=True)

        self.assertIn("Codex 对话全库统一视觉审阅", body)
        self.assertIn("1 / 1", body)
        self.assertIn("summer28-visual-rubric-v1", body)
        self.assertIn("analysis_rubric_contract", body)
        self.assertIn("无 Matcher · 无外部 AI · 无 embedding", body)
        self.assertIn("1 / 1 张", body)
        self.assertIn("全部当前图片已审阅", body)
        self.assertIn("C 级备选", body)
        self.assertIn("备选建议", body)
        self.assertNotIn("MATCHER PROVENANCE", body)
        self.assertNotIn("综合 86%", body)
        self.assertNotIn("人工视觉复核结果", body)

        c_body = self.client.get(
            "/product-library/trend-reports/summer-28-test?priority=C"
        ).get_data(as_text=True)
        self.assertIn("浅蓝格纹午餐包", c_body)
        a_body = self.client.get(
            "/product-library/trend-reports/summer-28-test?priority=A"
        ).get_data(as_text=True)
        self.assertIn("当前筛选没有结果", a_body)

    def test_legacy_v1_v2_v3_reports_still_reject_priority_c(self) -> None:
        legacy_v1 = self._report()
        legacy_v1["items"][0]["priority"] = "C"
        with self.assertRaisesRegex(SelectionReportError, "A 或 B"):
            normalize_selection_report(legacy_v1)

        legacy_v2 = self._report()
        legacy_v2["schema_version"] = 2
        legacy_v2["items"][0].pop("candidate_id")
        legacy_v2["items"][0].update(
            {"entity_kind": "candidate_item", "entity_id": self.candidate_id, "priority": "C"}
        )
        with self.assertRaisesRegex(SelectionReportError, "A 或 B"):
            normalize_selection_report(legacy_v2)

        legacy_v3 = copy.deepcopy(legacy_v2)
        legacy_v3["schema_version"] = 3
        legacy_v3["selection_method"] = "matcher_assisted_manual_review"
        legacy_v3["matcher_provenance"] = {
            "case_id": "summer-28-case",
            "case_source_sha256": "a" * 64,
            "vision_model": "vision-model-v1",
            "embedding_model": "embedding-model-v1",
            "index_version": "index-v1",
            "match_digest": "b" * 64,
            "eligible_totals": {
                "candidate_item": 1,
                "sampling": 0,
                "shipped": 0,
                "total": 1,
            },
            "match_total": 1,
            "selection_policy": "统一排序后人工复核。",
            "reviewer": "选品组",
            "reviewed_at": "2026-08-20T21:00:00+08:00",
        }
        with self.assertRaisesRegex(SelectionReportError, "A 或 B"):
            normalize_selection_report(legacy_v3)

    def test_v2_comparison_uses_positions_and_rejects_embedded_entity_fields(self) -> None:
        report = self._report_with_comparison()
        report["schema_version"] = 2
        report["items"][0].pop("candidate_id")
        report["items"][0].update(
            {"entity_kind": "candidate_item", "entity_id": self.candidate_id}
        )
        report["comparison_groups"][0].pop("candidate_ids")
        report["comparison_groups"][0]["item_positions"] = ["A01"]
        normalized = normalize_selection_report(report)
        self.assertEqual(
            normalized["comparison_groups"][0]["item_positions"], ["A01"]
        )
        write_selection_report(
            self.report_root,
            report,
            reference_source_root=self.reference_source_root,
        )
        self._login()
        rendered = self.client.get(
            "/product-library/trend-reports/summer-28-test"
        ).get_data(as_text=True)
        self.assertIn("粉彩野餐与浅蓝格纹午餐包", rendered)
        self.assertIn("候选素材 · 午餐包", rendered)

        wrong_reference = copy.deepcopy(report)
        wrong_reference["comparison_groups"][0]["item_positions"] = ["B99"]
        with self.assertRaisesRegex(SelectionReportError, "items.position"):
            normalize_selection_report(wrong_reference)
        embedded_product = copy.deepcopy(report)
        embedded_product["items"][0]["keycode"] = "NOT-ALLOWED"
        with self.assertRaisesRegex(SelectionReportError, "不能保存资料库实体字段"):
            normalize_selection_report(embedded_product)

    def test_candidate_report_rejects_formal_product_fields(self) -> None:
        report = self._report()
        report["items"][0]["keycode"] = "FORBIDDEN"
        with self.assertRaisesRegex(SelectionReportError, "正式产品字段"):
            normalize_selection_report(report)

    def test_signal_evidence_and_confidence_fail_closed(self) -> None:
        report = self._report()
        report["confirmed_signals"]["evidence"][0]["page"] = 17
        with self.assertRaisesRegex(SelectionReportError, "超出趋势文件页数"):
            normalize_selection_report(report)
        report = self._report()
        report["confirmed_signals"]["confidence"] = float("nan")
        with self.assertRaisesRegex(SelectionReportError, "0 到 1"):
            normalize_selection_report(report)

    def test_malformed_numbers_windows_name_and_reason_count_are_normalized(self) -> None:
        report = self._report()
        report["schema_version"] = "not-an-int"
        with self.assertRaisesRegex(SelectionReportError, "schema_version"):
            normalize_selection_report(report)
        report = self._report()
        report["source_document"]["page_count"] = float("inf")
        with self.assertRaisesRegex(SelectionReportError, "page_count"):
            normalize_selection_report(report)
        report = self._report()
        report["items"][0]["reasons"] = ["只有一条理由"]
        with self.assertRaisesRegex(SelectionReportError, "2 到 4"):
            normalize_selection_report(report)
        report = self._report()
        report["source_document"]["name"] = r"C:\\customer\\趋势.pdf"
        self.assertEqual(
            normalize_selection_report(report)["source_document"]["name"], "趋势.pdf"
        )

    def test_method_source_hash_and_filter_contract_are_explicit(self) -> None:
        report = self._report()
        report["selection_method"] = "ai_scored_unreviewed"
        with self.assertRaisesRegex(SelectionReportError, "manual_visual_review"):
            normalize_selection_report(report)
        report = self._report()
        report["source_document"]["sha256"] = ""
        with self.assertRaisesRegex(SelectionReportError, "sha256"):
            normalize_selection_report(report)
        report = self._report()
        report["items"][0]["trend_keys"] = ["未声明趋势"]
        with self.assertRaisesRegex(SelectionReportError, "trend_filters"):
            normalize_selection_report(report)

    def test_detail_loader_rejects_symlink_report_root(self) -> None:
        actual_root = self.root / "actual-reports"
        write_selection_report(actual_root, self.report)
        linked_root = self.root / "linked-reports"
        linked_root.symlink_to(actual_root, target_is_directory=True)
        with self.assertRaisesRegex(SelectionReportError, "报告目录无效"):
            load_selection_report(linked_root, "summer-28-test")

    def test_logged_in_list_and_detail_use_private_headers_and_filters(self) -> None:
        write_selection_report(self.report_root, self.report)
        anonymous = self.client.get("/product-library/trend-reports")
        self.assertEqual(anonymous.status_code, 302)
        self._login()
        listing = self.client.get("/product-library/trend-reports")
        self.assertEqual(listing.status_code, 200)
        self.assertIn("Summer 28 趋势选品推荐", listing.get_data(as_text=True))
        self.assertEqual(listing.headers["Cache-Control"], "private, no-store")
        detail = self.client.get("/product-library/trend-reports/summer-28-test?priority=A")
        body = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        self.assertIn("浅蓝格纹午餐包", body)
        self.assertIn("候选素材描述，不是正式产品名称", body)
        self.assertIn("藤编", body)
        self.assertIn("素材来源", body)
        self.assertIn("李锟-过往样品合集.xlsx · Sheet1-R02-image1.png", body)
        self.assertIn("灰纹大理石", body)
        self.assertIn("趋势文件解析", body)
        self.assertIn("整体解析结论", body)
        self.assertIn("16 页", body)
        self.assertIn("92%", body)
        self.assertIn("AI 整体解析置信度（参考）", body)
        self.assertIn("可回查页码与观察摘要", body)
        self.assertIn("观察摘要不等同于文档原文引述", body)
        self.assertIn("结构化趋势信号", body)
        self.assertIn("排除条件", body)
        self.assertIn("待确认项", body)
        self.assertIn("第 10 页", body)
        self.assertIn(f"/product-library/candidates/{self.candidate_id}", body)
        self.assertIn(f"assets/{self.asset_id}/thumbnail/gallery", body)
        empty = self.client.get("/product-library/trend-reports/summer-28-test?priority=B")
        self.assertIn("趋势文件解析", empty.get_data(as_text=True))
        self.assertIn("当前筛选没有结果", empty.get_data(as_text=True))

    def test_trend_analysis_handles_missing_confidence_and_uncertainties(self) -> None:
        report = self._report()
        report["confirmed_signals"]["confidence"] = None
        report["confirmed_signals"]["negative_constraints"] = []
        report["confirmed_signals"]["uncertainties"] = ["保温结构仍需样品确认"]
        report["confirmed_signals"]["evidence"] = []
        write_selection_report(self.report_root, report)
        self._login()

        response = self.client.get("/product-library/trend-reports/summer-28-test")
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("AI 整体解析置信度（参考）", body)
        self.assertIn("未提供", body)
        self.assertIn("本报告没有单独记录页码观察摘要", body)
        self.assertIn("未记录明确排除条件", body)
        self.assertIn("保温结构仍需样品确认", body)

    def test_invalid_report_identifier_returns_not_found(self) -> None:
        self._login()
        response = self.client.get("/product-library/trend-reports/..%2Fsecret")
        self.assertEqual(response.status_code, 404)

    def test_comparison_schema_is_canonical_and_cross_references_fail_closed(self) -> None:
        report = self._report_with_comparison()
        normalized = normalize_selection_report(report)
        self.assertEqual(normalized["comparison_groups"][0]["pages"], [10, 12])
        self.assertEqual(
            normalized["comparison_groups"][0]["candidate_ids"],
            [self.candidate_id],
        )

        duplicate = self._report_with_comparison()
        duplicate["comparison_groups"].append(
            copy.deepcopy(duplicate["comparison_groups"][0])
        )
        with self.assertRaisesRegex(SelectionReportError, "comparison_id 不能重复"):
            normalize_selection_report(duplicate)

        unknown_candidate = self._report_with_comparison()
        unknown_candidate["comparison_groups"][0]["candidate_ids"] = [
            "6aa2c521-57cc-4be4-b23f-2f9b79e19b77"
        ]
        with self.assertRaisesRegex(SelectionReportError, "必须引用本报告 items"):
            normalize_selection_report(unknown_candidate)

        unknown_trend = self._report_with_comparison()
        unknown_trend["comparison_groups"][0]["trend_keys"] = ["未声明趋势"]
        with self.assertRaisesRegex(SelectionReportError, "trend_filters"):
            normalize_selection_report(unknown_trend)

        invalid_page = self._report_with_comparison()
        invalid_page["comparison_groups"][0]["pages"] = [17]
        with self.assertRaisesRegex(SelectionReportError, "1 到 16"):
            normalize_selection_report(invalid_page)

    def test_comparison_reference_rejects_traversal_and_schema_conflicts(self) -> None:
        traversal = self._report_with_comparison()
        traversal["comparison_groups"][0]["reference"]["filename"] = "../secret.png"
        with self.assertRaisesRegex(SelectionReportError, "filename 无效"):
            normalize_selection_report(traversal)

        unsupported_type = self._report_with_comparison()
        unsupported_type["comparison_groups"][0]["reference"]["filename"] = "photo.jpg"
        with self.assertRaisesRegex(SelectionReportError, "只支持 PNG"):
            normalize_selection_report(unsupported_type)

        extra_field = self._report_with_comparison()
        extra_field["comparison_groups"][0]["reference"]["path"] = "/tmp/file.png"
        with self.assertRaisesRegex(SelectionReportError, "未支持字段"):
            normalize_selection_report(extra_field)

        too_many_pixels = self._report_with_comparison()
        too_many_pixels["comparison_groups"][0]["reference"]["width"] = 40_000_001
        with self.assertRaisesRegex(SelectionReportError, "40000000"):
            normalize_selection_report(too_many_pixels)

        wrong_container = self._report()
        wrong_container["comparison_groups"] = {}
        with self.assertRaisesRegex(SelectionReportError, "必须是数组"):
            normalize_selection_report(wrong_container)

    def test_comparison_write_requires_valid_source_and_installs_private_asset(self) -> None:
        report = self._report_with_comparison()
        with self.assertRaisesRegex(SelectionReportError, "reference_source_root"):
            write_selection_report(self.report_root, report)

        wrong_hash = self._report_with_comparison()
        wrong_hash["comparison_groups"][0]["reference"]["sha256"] = "b" * 64
        with self.assertRaisesRegex(SelectionReportError, "SHA-256"):
            write_selection_report(
                self.report_root,
                wrong_hash,
                reference_source_root=self.reference_source_root,
            )

        wrong_dimensions = self._report_with_comparison()
        wrong_dimensions["comparison_groups"][0]["reference"]["width"] = 31
        with self.assertRaisesRegex(SelectionReportError, "尺寸"):
            write_selection_report(
                self.report_root,
                wrong_dimensions,
                reference_source_root=self.reference_source_root,
            )

        first = write_selection_report(
            self.report_root,
            report,
            reference_source_root=self.reference_source_root,
        )
        asset_path = self._installed_reference_path(first["report"])
        self.assertEqual(first["status"], "written")
        self.assertEqual(asset_path.read_bytes(), self.reference_payload)
        self.assertEqual(asset_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(asset_path.parent.stat().st_mode & 0o777, 0o700)
        replay = write_selection_report(self.report_root, report)
        self.assertEqual(replay["status"], "idempotent_replay")

    def test_comparison_replace_uses_new_digest_without_overwriting_old_asset(self) -> None:
        original = self._report_with_comparison()
        first = write_selection_report(
            self.report_root,
            original,
            reference_source_root=self.reference_source_root,
        )["report"]
        old_asset = self._installed_reference_path(first)
        old_payload = old_asset.read_bytes()

        replacement_path = self.reference_source_root / "pastel-picnic-v2.png"
        Image.new("RGB", (32, 20), (244, 188, 200)).save(
            replacement_path,
            format="PNG",
        )
        replacement_payload = replacement_path.read_bytes()
        replacement = self._report_with_comparison()
        replacement["title"] = "Summer 28 趋势选品推荐 V2"
        replacement["comparison_groups"][0]["reference"] = {
            "filename": replacement_path.name,
            "sha256": hashlib.sha256(replacement_payload).hexdigest(),
            "size_bytes": len(replacement_payload),
            "width": 32,
            "height": 20,
        }
        second = write_selection_report(
            self.report_root,
            replacement,
            replace=True,
            expected_current_sha256=str(first["sha256"]),
            reference_source_root=self.reference_source_root,
        )["report"]
        new_asset = self._installed_reference_path(second)

        self.assertNotEqual(first["sha256"], second["sha256"])
        self.assertNotEqual(old_asset, new_asset)
        self.assertEqual(old_asset.read_bytes(), old_payload)
        self.assertEqual(new_asset.read_bytes(), replacement_payload)
        self.assertEqual(
            load_selection_report(self.report_root, "summer-28-test")["title"],
            "Summer 28 趋势选品推荐 V2",
        )

    def test_replace_cas_detects_tamper_and_records_private_rollback_audit(self) -> None:
        first_result = write_selection_report(self.report_root, self.report)
        first = first_result["report"]
        replacement = copy.deepcopy(self.report)
        replacement["title"] = "Summer 28 趋势选品推荐 V2"

        with self.assertRaisesRegex(SelectionReportError, "CAS 校验失败"):
            write_selection_report(
                self.report_root,
                replacement,
                replace=True,
                expected_current_sha256="f" * 64,
            )
        self.assertEqual(
            load_selection_report(self.report_root, self.report["report_id"])["sha256"],
            first["sha256"],
        )

        tampered = copy.deepcopy(self.report)
        tampered["title"] = "被外部改动的当前版本"
        tampered_payload = canonical_selection_report_bytes(tampered)
        target = self.report_root / f"{self.report['report_id']}.json"
        target.write_bytes(tampered_payload)
        target.chmod(0o600)
        tampered_sha256 = hashlib.sha256(tampered_payload).hexdigest()
        with self.assertRaisesRegex(SelectionReportError, "CAS 校验失败"):
            write_selection_report(
                self.report_root,
                replacement,
                replace=True,
                expected_current_sha256=str(first["sha256"]),
            )

        result = write_selection_report(
            self.report_root,
            replacement,
            replace=True,
            expected_current_sha256=tampered_sha256,
        )
        saved = result["report"]
        self.assertEqual(saved["title"], "Summer 28 趋势选品推荐 V2")
        history_directory = self.report_root / "_history" / self.report["report_id"]
        history_path = history_directory / f"{tampered_sha256}.json"
        revision_directory = (
            self.report_root
            / "_revisions"
            / self.report["report_id"]
            / str(saved["sha256"])
        )
        pointer_path = revision_directory / "rollback.json"
        self.assertEqual(history_path.read_bytes(), tampered_payload)
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        self.assertEqual(pointer["previous_sha256"], tampered_sha256)
        self.assertEqual(pointer["replacement_sha256"], saved["sha256"])
        self.assertEqual(
            pointer["previous_report"],
            f"_history/{self.report['report_id']}/{tampered_sha256}.json",
        )
        self.assertEqual(
            result["rollback_pointer"],
            f"_revisions/{self.report['report_id']}/{saved['sha256']}/rollback.json",
        )

        audit_path = self.report_root / str(result["audit_event"])
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(audit["action"], "replace")
        self.assertEqual(audit["expected_current_sha256"], tampered_sha256)
        self.assertEqual(audit["previous_sha256"], tampered_sha256)
        self.assertEqual(audit["report_sha256"], saved["sha256"])
        for private_path in (
            history_directory,
            revision_directory,
        ):
            self.assertEqual(private_path.stat().st_mode & 0o777, 0o700)
        for private_file in (history_path, pointer_path, audit_path):
            self.assertEqual(private_file.stat().st_mode & 0o777, 0o600)

    def test_replace_cas_serializes_racing_writers_under_one_flock(self) -> None:
        first = write_selection_report(self.report_root, self.report)["report"]
        left = copy.deepcopy(self.report)
        left["title"] = "并发替换 A"
        right = copy.deepcopy(self.report)
        right["title"] = "并发替换 B"
        barrier = threading.Barrier(2)

        def replace(report: dict[str, object]) -> tuple[str, object]:
            barrier.wait(timeout=5)
            try:
                return (
                    "written",
                    write_selection_report(
                        self.report_root,
                        report,
                        replace=True,
                        expected_current_sha256=str(first["sha256"]),
                    ),
                )
            except SelectionReportError as exc:
                return ("error", exc)

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(replace, (left, right)))

        written = [value for status, value in outcomes if status == "written"]
        errors = [value for status, value in outcomes if status == "error"]
        self.assertEqual(len(written), 1)
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), "CAS 校验失败")
        winner = dict(written[0])["report"]
        current = load_selection_report(self.report_root, self.report["report_id"])
        self.assertEqual(current["sha256"], winner["sha256"])
        self.assertIn(current["title"], {"并发替换 A", "并发替换 B"})

        history_path = (
            self.report_root
            / "_history"
            / self.report["report_id"]
            / f"{first['sha256']}.json"
        )
        self.assertEqual(history_path.read_bytes(), canonical_selection_report_bytes(self.report))
        audit_actions = sorted(
            json.loads(path.read_text(encoding="utf-8"))["action"]
            for path in (
                self.report_root / "_revisions" / self.report["report_id"]
            ).glob("*/audit.json")
        )
        self.assertEqual(audit_actions, ["create", "replace"])

    def test_precommit_faults_never_change_current_or_leave_committed_metadata(self) -> None:
        target = self.report_root / f"{self.report['report_id']}.json"
        original_write_audit = selection_report_store_module._write_audit_event

        def fail_after_audit(*args: object, **kwargs: object) -> object:
            original_write_audit(*args, **kwargs)
            raise RuntimeError("injected audit failure")

        with mock.patch.object(
            selection_report_store_module,
            "_write_audit_event",
            side_effect=fail_after_audit,
        ), self.assertRaisesRegex(RuntimeError, "audit failure"):
            write_selection_report(self.report_root, self.report)
        self.assertFalse(target.exists())
        self.assertFalse(
            any(
                (self.report_root / "_revisions" / self.report["report_id"]).glob(
                    "*/audit.json"
                )
            )
        )

        first = write_selection_report(self.report_root, self.report)["report"]
        current_before = target.read_bytes()
        replacement = copy.deepcopy(self.report)
        replacement["title"] = "预提交故障注入 V2"
        replacement_sha256 = hashlib.sha256(
            canonical_selection_report_bytes(replacement)
        ).hexdigest()
        original_write_pointer = selection_report_store_module._write_rollback_pointer

        def fail_after_pointer(*args: object, **kwargs: object) -> object:
            original_write_pointer(*args, **kwargs)
            raise RuntimeError("injected rollback failure")

        with mock.patch.object(
            selection_report_store_module,
            "_write_rollback_pointer",
            side_effect=fail_after_pointer,
        ), self.assertRaisesRegex(RuntimeError, "rollback failure"):
            write_selection_report(
                self.report_root,
                replacement,
                replace=True,
                expected_current_sha256=str(first["sha256"]),
            )
        self.assertEqual(target.read_bytes(), current_before)
        self.assertEqual(
            load_selection_report(self.report_root, self.report["report_id"])["sha256"],
            first["sha256"],
        )
        failed_revision = (
            self.report_root
            / "_revisions"
            / self.report["report_id"]
            / replacement_sha256
        )
        self.assertFalse((failed_revision / "rollback.json").exists())
        self.assertFalse((failed_revision / "audit.json").exists())

        with mock.patch.object(
            selection_report_store_module.os,
            "replace",
            side_effect=OSError("injected final replace failure"),
        ), self.assertRaisesRegex(OSError, "final replace failure"):
            write_selection_report(
                self.report_root,
                replacement,
                replace=True,
                expected_current_sha256=str(first["sha256"]),
            )
        self.assertEqual(target.read_bytes(), current_before)
        self.assertFalse((failed_revision / "rollback.json").exists())
        self.assertFalse((failed_revision / "audit.json").exists())
        self.assertFalse(any(self.report_root.glob(".*.tmp")))

    def test_final_commit_has_no_readback_and_reports_directory_fsync_warning(self) -> None:
        with mock.patch.object(
            selection_report_store_module,
            "load_selection_report",
            side_effect=AssertionError("post-commit readback must not run"),
        ):
            result = write_selection_report(self.report_root, self.report)
        self.assertEqual(result["status"], "written")

        warning_root = self.root / "warning-reports"
        original_fsync_directory = selection_report_store_module._fsync_directory

        def fail_only_final_directory(path: Path) -> None:
            if Path(path) == warning_root:
                raise OSError("injected directory fsync failure")
            original_fsync_directory(path)

        with mock.patch.object(
            selection_report_store_module,
            "_fsync_directory",
            side_effect=fail_only_final_directory,
        ):
            warning = write_selection_report(warning_root, self.report)
        self.assertEqual(
            warning["status"], "committed_with_durability_warning"
        )
        self.assertIn("fsync", str(warning["durability_warning"]))
        self.assertEqual(
            load_selection_report(warning_root, self.report["report_id"])["sha256"],
            warning["report"]["sha256"],
        )

    def test_consecutive_replacements_keep_immutable_audit_rollback_references(self) -> None:
        first = write_selection_report(self.report_root, self.report)["report"]
        second_report = copy.deepcopy(self.report)
        second_report["title"] = "连续替换 V2"
        second = write_selection_report(
            self.report_root,
            second_report,
            replace=True,
            expected_current_sha256=str(first["sha256"]),
        )
        second_audit_path = self.report_root / str(second["audit_event"])
        second_audit_before = second_audit_path.read_bytes()

        third_report = copy.deepcopy(self.report)
        third_report["title"] = "连续替换 V3"
        third = write_selection_report(
            self.report_root,
            third_report,
            replace=True,
            expected_current_sha256=str(second["report"]["sha256"]),
        )
        self.assertEqual(second_audit_path.read_bytes(), second_audit_before)
        second_audit = json.loads(second_audit_before)
        third_audit = json.loads(
            (self.report_root / str(third["audit_event"])).read_text(
                encoding="utf-8"
            )
        )
        self.assertNotEqual(
            second_audit["rollback_pointer"], third_audit["rollback_pointer"]
        )
        self.assertEqual(
            second_audit["rollback_pointer"], second["rollback_pointer"]
        )
        self.assertEqual(third_audit["rollback_pointer"], third["rollback_pointer"])
        current_pointer = json.loads(
            (self.report_root / f"{self.report['report_id']}.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            current_pointer["report_sha256"], third["report"]["sha256"]
        )
        for result in (second, third):
            revision = (
                self.report_root
                / "_revisions"
                / self.report["report_id"]
                / str(result["report"]["sha256"])
                / "report.json"
            )
            self.assertEqual(
                hashlib.sha256(revision.read_bytes()).hexdigest(),
                result["report"]["sha256"],
            )

    def test_comparison_write_rejects_fake_png_missing_and_symlink_source(self) -> None:
        missing = self._report_with_comparison()
        missing["comparison_groups"][0]["reference"]["filename"] = "missing.png"
        with self.assertRaisesRegex(SelectionReportError, "不存在"):
            write_selection_report(
                self.report_root,
                missing,
                reference_source_root=self.reference_source_root,
            )

        fake_path = self.reference_source_root / "fake.png"
        fake_path.write_bytes(b"not-a-real-png")
        fake = self._report_with_comparison()
        fake["comparison_groups"][0]["reference"].update(
            {
                "filename": fake_path.name,
                "sha256": hashlib.sha256(fake_path.read_bytes()).hexdigest(),
                "size_bytes": fake_path.stat().st_size,
                "width": 1,
                "height": 1,
            }
        )
        with self.assertRaisesRegex(SelectionReportError, "有效 PNG"):
            write_selection_report(
                self.report_root,
                fake,
                reference_source_root=self.reference_source_root,
            )

        link_path = self.reference_source_root / "linked.png"
        link_path.symlink_to(self.reference_path)
        linked = self._report_with_comparison()
        linked["comparison_groups"][0]["reference"]["filename"] = link_path.name
        with self.assertRaisesRegex(SelectionReportError, "不是普通文件"):
            write_selection_report(
                self.report_root,
                linked,
                reference_source_root=self.reference_source_root,
            )

    def test_reference_route_is_private_and_fails_closed(self) -> None:
        report = self._report_with_comparison()
        saved = write_selection_report(
            self.report_root,
            report,
            reference_source_root=self.reference_source_root,
        )["report"]
        route = "/product-library/trend-reports/summer-28-test/references/pastel-picnic"
        anonymous = self.client.get(route)
        self.assertEqual(anonymous.status_code, 302)
        self._login()
        response = self.client.get(route)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.reference_payload)
        self.assertEqual(response.mimetype, "image/png")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Content-Security-Policy"], "sandbox")
        self.assertEqual(
            response.headers["Cross-Origin-Resource-Policy"], "same-origin"
        )
        detail = self.client.get("/product-library/trend-reports/summer-28-test")
        detail_body = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        self.assertIn("趋势素材与候选选品对照", detail_body)
        self.assertIn(route, detail_body)
        self.assertEqual(
            self.client.get(
                "/product-library/trend-reports/missing/references/pastel-picnic"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                "/product-library/trend-reports/summer-28-test/references/missing"
            ).status_code,
            404,
        )
        self.assertTrue(saved["comparison_groups"])

    def test_installed_reference_tamper_and_symlink_are_rejected(self) -> None:
        report = self._report_with_comparison()
        saved = write_selection_report(
            self.report_root,
            report,
            reference_source_root=self.reference_source_root,
        )["report"]
        asset_path = self._installed_reference_path(saved)
        asset_path.write_bytes(b"x" * len(self.reference_payload))
        os.chmod(asset_path, 0o600)
        with self.assertRaisesRegex(SelectionReportError, "SHA-256"):
            write_selection_report(self.report_root, report)
        self._login()
        route = "/product-library/trend-reports/summer-28-test/references/pastel-picnic"
        self.assertEqual(self.client.get(route).status_code, 404)

        asset_path.unlink()
        asset_path.symlink_to(self.reference_path)
        with self.assertRaisesRegex(SelectionReportError, "不是普通文件"):
            write_selection_report(self.report_root, report)
        self.assertEqual(self.client.get(route).status_code, 404)

    def test_selection_card_images_are_contained_in_a_fixed_frame(self) -> None:
        styles = (
            Path(__file__).resolve().parents[1] / "static" / "styles.css"
        ).read_text(encoding="utf-8")
        anchor_rule = styles.split(".selection-report-image > a {", 1)[1].split(
            "}", 1
        )[0]
        image_rule = styles.rsplit(".selection-report-image img {", 1)[1].split(
            "}", 1
        )[0]

        self.assertIn("position: absolute;", anchor_rule)
        self.assertIn("inset: 0;", anchor_rule)
        self.assertIn("min-width: 0;", anchor_rule)
        self.assertIn("min-height: 0;", anchor_rule)
        self.assertIn("width: 100%;", image_rule)
        self.assertIn("height: 100%;", image_rule)
        self.assertIn("object-fit: contain;", image_rule)
        self.assertNotIn("width: auto;", image_rule)
        self.assertNotIn("height: auto;", image_rule)

    def test_import_cli_accepts_reference_source_root(self) -> None:
        input_path = self.root / "selection-report.json"
        input_path.write_text(
            json.dumps(self._report_with_comparison(), ensure_ascii=False),
            encoding="utf-8",
        )
        cli_report_root = self.root / "cli-reports"
        completed = subprocess.run(
            [
                sys.executable,
                str(
                    Path(__file__).resolve().parents[1]
                    / "scripts"
                    / "import_trend_selection_report.py"
                ),
                str(input_path),
                str(cli_report_root),
                "--reference-source-root",
                str(self.reference_source_root),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "written")
        self.assertEqual(result["comparison_total"], 1)

    def test_import_cli_replace_requires_and_uses_expected_current_sha256(self) -> None:
        first = write_selection_report(self.report_root, self.report)["report"]
        replacement = copy.deepcopy(self.report)
        replacement["title"] = "Summer 28 CLI CAS V2"
        input_path = self.root / "selection-report-replacement.json"
        input_path.write_text(
            json.dumps(replacement, ensure_ascii=False),
            encoding="utf-8",
        )
        command = [
            sys.executable,
            str(
                Path(__file__).resolve().parents[1]
                / "scripts"
                / "import_trend_selection_report.py"
            ),
            str(input_path),
            str(self.report_root),
            "--replace",
        ]
        missing_cas = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(missing_cas.returncode, 0)
        self.assertIn("expected_current_sha256", missing_cas.stderr)
        self.assertEqual(
            load_selection_report(self.report_root, self.report["report_id"])["sha256"],
            first["sha256"],
        )

        completed = subprocess.run(
            command
            + ["--expected-current-sha256", str(first["sha256"])],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "written")
        self.assertEqual(
            load_selection_report(self.report_root, self.report["report_id"])["title"],
            "Summer 28 CLI CAS V2",
        )


if __name__ == "__main__":
    unittest.main()
