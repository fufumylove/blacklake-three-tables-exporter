from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from portal_tools.product_library.candidate_store import (
    add_candidate_asset,
    create_candidate_blob,
    create_candidate_item,
    ensure_candidate_store,
)
from portal_tools.product_matcher.selection_report_store import (
    SelectionReportError,
    canonical_selection_report_bytes,
    load_selection_report,
    load_selection_report_manual_evidence,
    write_selection_report,
)
from product_library_store import add_asset, ensure_store, upsert_product
from scripts.build_manual_visual_selection_report import (
    MANUAL_ANALYSIS_ENGINE,
    MANUAL_ALL_IMAGE_POLICY,
    MANUAL_LEGACY_CONTEXT_POLICY,
    ManualVisualReportBuildError,
    build_report,
    canonical_manual_review_evidence_bytes,
    snapshot_document,
    validate_report_against_evidence,
    write_package,
)
from scripts.import_trend_selection_report import import_selection_report


class ManualVisualSelectionReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "product-library.db"
        self.asset_root = self.root / "assets"
        self.asset_root.mkdir()
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)

        product_payload = b"current-product-image"
        product_digest = hashlib.sha256(product_payload).hexdigest()
        product_relpath = "products/manual-product.png"
        product_path = self.asset_root / product_relpath
        product_path.parent.mkdir(parents=True)
        product_path.write_bytes(product_payload)
        product, _created = upsert_product(
            self.db_path,
            keycode="MANUAL-001",
            name_zh="统一视觉杯",
            lifecycle_status="sampling",
            user_id=1,
        )
        add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="manual-product.png",
            stored_relpath=product_relpath,
            mimetype="image/png",
            size_bytes=len(product_payload),
            sha256=product_digest,
            uploaded_by_user_id=1,
        )
        self.product_id = str(product["id"])

        candidate_payload = b"current-candidate-image"
        candidate_digest = hashlib.sha256(candidate_payload).hexdigest()
        candidate_relpath = f"candidate_pool/blobs/{candidate_digest[:2]}/{candidate_digest}.png"
        candidate_path = self.asset_root / candidate_relpath
        candidate_path.parent.mkdir(parents=True)
        candidate_path.write_bytes(candidate_payload)
        create_candidate_blob(
            self.db_path,
            sha256=candidate_digest,
            stored_relpath=candidate_relpath,
            mimetype="image/png",
            size_bytes=len(candidate_payload),
            width=32,
            height=32,
        )
        candidate = create_candidate_item(
            self.db_path,
            content_hash=candidate_digest,
            grouping_kind="single",
        )
        add_candidate_asset(
            self.db_path,
            candidate_id=candidate["id"],
            blob_sha256=candidate_digest,
            asset_role="primary",
            original_name="candidate.png",
        )
        self.candidate_id = str(candidate["id"])

        self.snapshot = snapshot_document(
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        self.recipe_path = self.root / "review.json"
        self._write_recipe()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _confirmed_signals(self) -> dict[str, object]:
        return {
            "target_categories": ["杯壶"],
            "colors": ["浅蓝"],
            "materials": [],
            "forms": ["圆润"],
            "patterns": [],
            "style_moods": ["Summer 28"],
            "functional_features": [],
            "use_scenarios": ["户外"],
            "target_audiences": [],
            "negative_constraints": [],
            "uncertainties": [],
            "confidence": 0.9,
            "evidence": [{"page": 1, "region": "整页", "signal": "浅蓝户外"}],
            "summary": "浅蓝、圆润和户外使用是已确认趋势。",
        }

    def _write_recipe(self, mutate=None) -> dict[str, object]:
        assets = {
            (str(row["entity_kind"]), str(row["entity_id"])): str(row["asset_key"])
            for row in self.snapshot["image_manifest"]
        }
        recipe: dict[str, object] = {
            "schema_version": 1,
            "review_run_id": str(uuid.uuid4()),
            "thread_ref": "summer28-codex-review",
            "reviewer": "OpenAI Codex conversation",
            "reviewed_at": "2026-08-21T10:00:00+08:00",
            "selection_policy": "按同一 rubric 逐实体审阅全部当前图片，再形成可解释选品。",
            "source_document": {
                "name": "Summer28.pdf",
                "sha256": "a" * 64,
                "page_count": 2,
            },
            "confirmed_signals": self._confirmed_signals(),
            "trend_filters": ["浅蓝户外"],
            "report_id": "summer28-manual-v4",
            "title": "Summer 28 全库视觉选品",
            "subtitle": "Codex 对话统一重解析",
            "summary": "同一清单、同一 rubric、逐实体全部图片审阅。",
            "created_at": "2026-08-21T10:05:00+08:00",
            "comparison_groups": [],
            "analysis_engine": MANUAL_ANALYSIS_ENGINE,
            "external_ai_used": False,
            "embedding_used": False,
            "legacy_context_policy": MANUAL_LEGACY_CONTEXT_POLICY,
            "analysis_rubric": {
                "version": "summer28-visual-rubric-v1",
                "all_image_policy": MANUAL_ALL_IMAGE_POLICY,
                "criteria": ["颜色与情绪", "造型与比例", "材质表达", "场景适配"],
            },
            "expected_library_manifest_sha256": self.snapshot[
                "library_manifest_sha256"
            ],
            "expected_image_manifest_sha256": self.snapshot[
                "image_manifest_sha256"
            ],
            "reviews": [
                {
                    "entity_kind": "product",
                    "entity_id": self.product_id,
                    "decision": "selected",
                    "conclusion": "浅蓝圆润杯型符合趋势。",
                    "trend_keys": ["浅蓝户外"],
                    "reasons": ["浅蓝色与趋势色一致。", "圆润比例适合户外饮用场景。"],
                    "differences": ["最终材质仍需确认。"],
                    "image_reviews": [
                        {
                            "asset_key": assets[("product", self.product_id)],
                            "status": "reviewed",
                        }
                    ],
                    "report_item": {
                        "position": "A01",
                        "priority": "A",
                        "display_label": "浅蓝圆润杯",
                        "category_hint": "杯壶",
                        "evidence_pages": [1],
                        "tags": ["浅蓝", "圆润"],
                    },
                },
                {
                    "entity_kind": "candidate_item",
                    "entity_id": self.candidate_id,
                    "decision": "rejected",
                    "conclusion": "图案表达偏离当前趋势。",
                    "trend_keys": [],
                    "reasons": ["视觉情绪与浅蓝户外方向不一致。"],
                    "differences": [],
                    "image_reviews": [
                        {
                            "asset_key": assets[("candidate_item", self.candidate_id)],
                            "status": "reviewed",
                        }
                    ],
                    "report_item": None,
                },
            ],
        }
        if mutate is not None:
            mutate(recipe)
        self.recipe_path.write_text(
            json.dumps(recipe, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        return recipe

    def test_build_import_and_immutable_evidence_round_trip(self) -> None:
        report, evidence = build_report(
            review_path=self.recipe_path,
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        self.assertEqual(report["schema_version"], 4)
        self.assertEqual(report["manual_review_provenance"]["coverage_status"], "complete")
        self.assertEqual(
            report["manual_review_provenance"]["eligible_totals"],
            {"candidate_item": 1, "sampling": 1, "shipped": 0, "total": 2},
        )
        self.assertEqual(
            report["manual_review_provenance"]["image_totals"],
            {
                "eligible": 2,
                "reviewed": 2,
                "unreadable": 0,
                "missing": 0,
                "entities_without_images": 0,
            },
        )
        self.assertNotIn("matcher_provenance", report)
        self.assertNotIn("match_ref", report["items"][0])
        self.assertNotIn("score", report["items"][0])
        verification = validate_report_against_evidence(report, evidence)
        self.assertEqual(verification["status"], "verified")

        package = self.root / "package"
        write_package(report=report, evidence=evidence, output_dir=package)
        report_root = self.root / "reports"
        imported = import_selection_report(
            report_json=package / "summer28-manual-v4.json",
            report_root=report_root,
            product_db_path=self.db_path,
            product_asset_root=self.asset_root,
            manual_evidence_path=package / "manual-review-evidence.json",
        )
        self.assertEqual(imported["provenance_verification"]["status"], "verified")
        self.assertEqual(
            load_selection_report_manual_evidence(report_root, "summer28-manual-v4"),
            canonical_manual_review_evidence_bytes(evidence),
        )

    def test_builder_accepts_priority_c_and_rejects_unknown_priority(self) -> None:
        def use_priority_c(recipe: dict[str, object]) -> None:
            recipe["reviews"][0]["report_item"].update(
                {"position": "C01", "priority": "C"}
            )

        self._write_recipe(use_priority_c)
        report, _evidence = build_report(
            review_path=self.recipe_path,
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        self.assertEqual(report["items"][0]["priority"], "C")
        self.assertEqual(report["items"][0]["position"], "C01")

        def use_unknown_priority(recipe: dict[str, object]) -> None:
            recipe["reviews"][0]["report_item"]["priority"] = "D"

        self._write_recipe(use_unknown_priority)
        with self.assertRaisesRegex(ManualVisualReportBuildError, "A、B 或 C"):
            build_report(
                review_path=self.recipe_path,
                product_db_path=self.db_path,
                asset_root=self.asset_root,
            )

    def test_v4_import_replaces_legacy_v1_with_cas_and_rollback_history(self) -> None:
        legacy_report = {
            "schema_version": 1,
            "report_id": "summer28-manual-v4",
            "title": "Summer 28 旧版选品",
            "subtitle": "legacy v1",
            "summary": "替换前的旧式单文件报告。",
            "created_at": "2026-08-20T10:00:00+08:00",
            "selection_method": "manual_visual_review",
            "source_document": {
                "name": "Summer28.pdf",
                "sha256": "a" * 64,
                "page_count": 2,
            },
            "confirmed_signals": self._confirmed_signals(),
            "trend_filters": ["浅蓝户外"],
            "items": [
                {
                    "candidate_id": self.candidate_id,
                    "position": "A01",
                    "priority": "A",
                    "display_label": "旧版候选项",
                    "category_hint": "杯壶",
                    "evidence_pages": [1],
                    "trend_keys": ["浅蓝户外"],
                    "tags": ["浅蓝"],
                    "reasons": ["旧版人工结论。", "旧版页面证据。"],
                    "differences": [],
                }
            ],
        }
        report_root = self.root / "legacy-reports"
        report_root.mkdir(mode=0o700)
        legacy_payload = canonical_selection_report_bytes(legacy_report)
        legacy_sha256 = hashlib.sha256(legacy_payload).hexdigest()
        legacy_path = report_root / "summer28-manual-v4.json"
        legacy_path.write_bytes(legacy_payload)
        legacy_path.chmod(0o600)

        report, evidence = build_report(
            review_path=self.recipe_path,
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        package = self.root / "replacement-package"
        write_package(report=report, evidence=evidence, output_dir=package)
        imported = import_selection_report(
            report_json=package / "summer28-manual-v4.json",
            report_root=report_root,
            replace=True,
            expected_current_sha256=legacy_sha256,
            product_db_path=self.db_path,
            product_asset_root=self.asset_root,
            manual_evidence_path=package / "manual-review-evidence.json",
        )

        current = load_selection_report(report_root, "summer28-manual-v4")
        self.assertIsNotNone(current)
        self.assertEqual(current["schema_version"], 4)
        self.assertEqual(current["sha256"], imported["report"]["sha256"])
        self.assertEqual(
            (
                report_root
                / "_history"
                / "summer28-manual-v4"
                / f"{legacy_sha256}.json"
            ).read_bytes(),
            legacy_payload,
        )
        rollback = json.loads(
            (report_root / str(imported["rollback_pointer"])).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(rollback["previous_sha256"], legacy_sha256)
        self.assertEqual(rollback["replacement_sha256"], current["sha256"])

    def test_missing_image_review_and_legacy_matcher_fields_fail_closed(self) -> None:
        def omit_image(recipe: dict[str, object]) -> None:
            recipe["reviews"][1]["image_reviews"] = []

        self._write_recipe(omit_image)
        with self.assertRaisesRegex(ManualVisualReportBuildError, "逐图片精确覆盖"):
            build_report(
                review_path=self.recipe_path,
                product_db_path=self.db_path,
                asset_root=self.asset_root,
            )

        def inject_score(recipe: dict[str, object]) -> None:
            recipe["reviews"][0]["score"] = 0.99

        self._write_recipe(inject_score)
        with self.assertRaisesRegex(ManualVisualReportBuildError, "字段无效"):
            build_report(
                review_path=self.recipe_path,
                product_db_path=self.db_path,
                asset_root=self.asset_root,
            )

    def test_asset_drift_blocks_build_and_import_before_current_pointer(self) -> None:
        report, evidence = build_report(
            review_path=self.recipe_path,
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        package = self.root / "package"
        write_package(report=report, evidence=evidence, output_dir=package)
        product_asset = self.asset_root / "products/manual-product.png"
        product_asset.write_bytes(b"drifted-product-image")

        with self.assertRaisesRegex(ManualVisualReportBuildError, "实际 SHA-256"):
            build_report(
                review_path=self.recipe_path,
                product_db_path=self.db_path,
                asset_root=self.asset_root,
            )
        report_root = self.root / "reports"
        with self.assertRaisesRegex(SelectionReportError, "schema v4 provenance"):
            import_selection_report(
                report_json=package / "summer28-manual-v4.json",
                report_root=report_root,
                product_db_path=self.db_path,
                product_asset_root=self.asset_root,
                manual_evidence_path=package / "manual-review-evidence.json",
            )
        self.assertFalse((report_root / "summer28-manual-v4.json").exists())

    def test_store_requires_guard_evidence_and_rejects_matcher_claims(self) -> None:
        report, evidence = build_report(
            review_path=self.recipe_path,
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        evidence_payload = canonical_manual_review_evidence_bytes(evidence)
        with self.assertRaisesRegex(SelectionReportError, "证据包"):
            write_selection_report(self.root / "missing-evidence", report)
        with self.assertRaisesRegex(SelectionReportError, "pre_write_guard"):
            write_selection_report(
                self.root / "missing-guard",
                report,
                manual_evidence_payload=evidence_payload,
            )
        fake_matcher = copy.deepcopy(report)
        fake_matcher["matcher_provenance"] = {"case_id": "fake"}
        with self.assertRaisesRegex(SelectionReportError, "未支持字段"):
            write_selection_report(
                self.root / "fake-matcher",
                fake_matcher,
                manual_evidence_payload=evidence_payload,
            )
        fake_score = copy.deepcopy(report)
        fake_score["items"][0]["match_ref"] = {"rank": 1, "score": 1.0}
        with self.assertRaisesRegex(SelectionReportError, "未支持字段"):
            write_selection_report(
                self.root / "fake-score",
                fake_score,
                manual_evidence_payload=evidence_payload,
            )


if __name__ == "__main__":
    unittest.main()
