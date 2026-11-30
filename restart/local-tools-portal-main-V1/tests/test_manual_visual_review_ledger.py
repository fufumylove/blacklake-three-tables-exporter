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
from product_library_store import add_asset, ensure_store, upsert_product
from scripts.build_manual_visual_selection_report import build_report, snapshot_document
from scripts.manual_visual_review_ledger import (
    ANNOTATION_SCHEMA_VERSION,
    DECISION_SCHEMA_VERSION,
    FREEZE_IMAGE_SCHEMA_VERSION,
    FREEZE_LIBRARY_SCHEMA_VERSION,
    RECIPE_ENVELOPE_SCHEMA_VERSION,
    TREND_KEY_CATALOG_SCHEMA_VERSION,
    ManualReviewLedgerError,
    canonical_bytes,
    finalize_recipe,
    import_annotations,
    initialize_ledger,
    ledger_progress,
)


class ManualVisualReviewLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "product-library.db"
        self.asset_root = self.root / "assets"
        self.asset_root.mkdir()
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)

        product, _created = upsert_product(
            self.db_path,
            keycode="LEDGER-001",
            name_zh="账本测试杯",
            lifecycle_status="sampling",
            user_id=1,
        )
        self.product_id = str(product["id"])
        for index, payload in enumerate((b"product-front", b"product-side"), start=1):
            digest = hashlib.sha256(payload).hexdigest()
            relpath = f"products/ledger-{index}.png"
            target = self.asset_root / relpath
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            add_asset(
                self.db_path,
                product_id=int(self.product_id),
                asset_type="image",
                original_name=f"ledger-{index}.png",
                stored_relpath=relpath,
                mimetype="image/png",
                size_bytes=len(payload),
                sha256=digest,
                uploaded_by_user_id=1,
            )

        no_image, _created = upsert_product(
            self.db_path,
            keycode="LEDGER-002",
            name_zh="无图测试实体",
            lifecycle_status="shipped",
            user_id=1,
        )
        self.no_image_product_id = str(no_image["id"])

        candidate_payload = b"candidate-unreadable-header-fixture"
        candidate_digest = hashlib.sha256(candidate_payload).hexdigest()
        candidate_relpath = (
            f"candidate_pool/blobs/{candidate_digest[:2]}/{candidate_digest}.png"
        )
        candidate_target = self.asset_root / candidate_relpath
        candidate_target.parent.mkdir(parents=True, exist_ok=True)
        candidate_target.write_bytes(candidate_payload)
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
        self.freeze_library, self.freeze_images = self._freeze_rows()
        self.trend_catalog = {
            "schema_version": TREND_KEY_CATALOG_SCHEMA_VERSION,
            "trend_keys": ["trend-direct", "trend-conflict"],
        }
        self.ledger = self._initialize()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def _jsonl_payload(rows: list[dict[str, object]]) -> bytes:
        return b"\n".join(canonical_bytes(row) for row in rows) + b"\n"

    def _freeze_rows(self) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        images_by_entity: dict[tuple[str, str], list[dict[str, object]]] = {}
        freeze_images: list[dict[str, object]] = []
        for ordinal, image in enumerate(self.snapshot["image_manifest"], start=1):
            identity = (str(image["entity_kind"]), str(image["entity_id"]))
            images_by_entity.setdefault(identity, []).append(image)
            freeze_kind = "candidate" if identity[0] == "candidate_item" else "product"
            unreadable = identity == ("candidate_item", self.candidate_id)
            header_status = "unreadable" if unreadable else "ok"
            freeze_images.append(
                {
                    "actual": {
                        "error_type": "fixture" if unreadable else "",
                        "format": "" if unreadable else "PNG",
                        "frame_count": 0 if unreadable else 1,
                        "header_parse_status": header_status,
                        "height": None if unreadable else 32,
                        "mode": "" if unreadable else "RGB",
                        "safety_flag": "",
                        "sha256": image["content_sha256"],
                        "size_bytes": image["actual_size_bytes"],
                        "width": None if unreadable else 32,
                    },
                    "asset_id": image["asset_id"],
                    "asset_role": image["asset_role"],
                    "asset_type": "image",
                    "database_metadata": {
                        "reference_only": True,
                        "sha256": image["declared_sha256"],
                        "size_bytes": image["declared_size_bytes"],
                    },
                    "database_sha_matches_actual": (
                        not image["declared_sha256"]
                        or image["declared_sha256"] == image["content_sha256"]
                    ),
                    "database_size_matches_actual": (
                        image["declared_size_bytes"] == image["actual_size_bytes"]
                    ),
                    "entity_id": identity[1],
                    "entity_kind": freeze_kind,
                    "import_batch_ids": [],
                    "is_primary": image["asset_role"] == "primary",
                    "lifecycle": (
                        "candidate"
                        if freeze_kind == "candidate"
                        else next(
                            row["lifecycle_status"]
                            for row in self.snapshot["library_manifest"]
                            if (row["entity_kind"], row["entity_id"]) == identity
                        )
                    ),
                    "ordinal": ordinal,
                    "original_name": image["original_name"],
                    "processing_batch_id": "fixture-001",
                    "schema_version": FREEZE_IMAGE_SCHEMA_VERSION,
                    "sort_order": image["sort_order"],
                    "stored_relpath": image["stored_relpath"],
                }
            )

        freeze_library: list[dict[str, object]] = []
        for ordinal, entity in enumerate(self.snapshot["library_manifest"], start=1):
            identity = (str(entity["entity_kind"]), str(entity["entity_id"]))
            images = images_by_entity.get(identity, [])
            freeze_kind = "candidate" if identity[0] == "candidate_item" else "product"
            ok_count = sum(
                not (identity == ("candidate_item", self.candidate_id)) for _row in images
            )
            visual_status = (
                "no_image"
                if not images
                else "header_parse_ok"
                if ok_count == len(images)
                else "header_unreadable"
                if ok_count == 0
                else "partial_header_parse"
            )
            freeze_library.append(
                {
                    "actual_image_bytes": sum(
                        int(row["actual_size_bytes"]) for row in images
                    ),
                    "eligible_state": "active",
                    "entity_id": identity[1],
                    "entity_kind": freeze_kind,
                    "existing_category": {
                        "reference_only": True,
                        "category_name": "旧分类不得复制",
                    },
                    "existing_description": {
                        "reference_only": True,
                        "name_zh": "旧名称不得复制",
                        "material": "旧材质不得复制",
                    },
                    "header_parse_ok_count": ok_count,
                    "identity": {"fixture": identity[1]},
                    "image_asset_ids": [str(row["asset_id"]) for row in images],
                    "image_count": len(images),
                    "import_lineage": {"status": "fixture"},
                    "lifecycle": (
                        "candidate"
                        if freeze_kind == "candidate"
                        else entity["lifecycle_status"]
                    ),
                    "ordinal": ordinal,
                    "primary_asset_id": (
                        str(images[0]["asset_id"]) if images else None
                    ),
                    "processing_batch_id": "fixture-001",
                    "schema_version": FREEZE_LIBRARY_SCHEMA_VERSION,
                    "visual_status": visual_status,
                }
            )
        return freeze_library, freeze_images

    def _initialize(self) -> dict[str, object]:
        return initialize_ledger(
            snapshot_value=self.snapshot,
            snapshot_payload=canonical_bytes(self.snapshot),
            freeze_library_rows=self.freeze_library,
            freeze_library_payload=self._jsonl_payload(self.freeze_library),
            freeze_image_rows=self.freeze_images,
            freeze_image_payload=self._jsonl_payload(self.freeze_images),
            trend_key_catalog=self.trend_catalog,
        )

    def _entity(self, kind: str, entity_id: str) -> dict[str, object]:
        return next(
            row
            for row in self.ledger["entities"]
            if row["entity_kind"] == kind and row["entity_id"] == entity_id
        )

    def _annotation(
        self,
        kind: str,
        entity_id: str,
        *,
        review_state: str,
        asset_status: str = "reviewed",
        trend_cues: list[str] | None = None,
    ) -> dict[str, object]:
        entity = self._entity(kind, entity_id)
        asset_reviews = [
            {"asset_key": asset["asset_key"], "status": asset_status}
            for asset in entity["assets"]
        ]
        evidence = (
            [
                {
                    "level": "V",
                    "statement": "主对话对当前图片作出的直接视觉观察。",
                    "asset_keys": [asset["asset_key"] for asset in entity["assets"]],
                    "pages": [],
                }
            ]
            if review_state == "reviewed"
            else []
        )
        return {
            "schema_version": ANNOTATION_SCHEMA_VERSION,
            "entity_kind": kind,
            "entity_id": entity_id,
            "review_state": review_state,
            "asset_reviews": asset_reviews,
            "visual_observations": {
                "colors": ["浅蓝"] if review_state == "reviewed" else [],
                "material_evidence": [
                    {"classification": "结构可见成分未知", "observation": "硬质釉面外观"}
                ]
                if review_state == "reviewed"
                else [{"classification": "未知", "observation": "无法确认"}],
                "forms": ["圆润"] if review_state == "reviewed" else [],
                "surfaces": ["光洁"] if review_state == "reviewed" else [],
                "patterns": [],
                "crafts": [],
                "scenes": ["户外"] if review_state == "reviewed" else [],
            },
            "trend_cues": list(trend_cues or []),
            "evidence": evidence,
            "uncertainties": ["成分未知"],
            "summer28_relevance": (
                "direct" if trend_cues else "unassessed"
            ),
            "legacy_context_used": False,
        }

    def _completed_ledger(self) -> dict[str, object]:
        product_annotation = self._annotation(
            "product",
            self.product_id,
            review_state="reviewed",
            trend_cues=["trend-direct"],
        )
        first = import_annotations(
            self.ledger,
            [product_annotation],
            annotation_payload=self._jsonl_payload([product_annotation]),
        )
        no_image_annotation = self._annotation(
            "product", self.no_image_product_id, review_state="unreviewable"
        )
        candidate_annotation = self._annotation(
            "candidate_item",
            self.candidate_id,
            review_state="unreviewable",
            asset_status="unreadable",
        )
        rows = [no_image_annotation, candidate_annotation]
        return import_annotations(
            first,
            rows,
            annotation_payload=self._jsonl_payload(rows),
        )

    def _decisions(self) -> list[dict[str, object]]:
        return [
            {
                "schema_version": DECISION_SCHEMA_VERSION,
                "entity_kind": "product",
                "entity_id": self.product_id,
                "decision": "selected",
            },
            {
                "schema_version": DECISION_SCHEMA_VERSION,
                "entity_kind": "product",
                "entity_id": self.no_image_product_id,
                "decision": "unreviewable",
            },
            {
                "schema_version": DECISION_SCHEMA_VERSION,
                "entity_kind": "candidate_item",
                "entity_id": self.candidate_id,
                "decision": "unreviewable",
            },
        ]

    def _envelope(self) -> dict[str, object]:
        presentations = []
        for decision in self._decisions():
            selected = decision["decision"] == "selected"
            presentations.append(
                {
                    "entity_kind": decision["entity_kind"],
                    "entity_id": decision["entity_id"],
                    "conclusion": "主对话显式提供的实体结论。",
                    "reasons": (
                        ["直接视觉证据支持。", "趋势文件证据支持。"]
                        if selected
                        else ["无法完成全部图片视觉复核。"]
                    ),
                    "differences": ["材质成分仍需确认。"],
                    "report_item": (
                        {
                            "position": "C01",
                            "priority": "C",
                            "display_label": "账本测试杯",
                            "category_hint": "杯具",
                            "evidence_pages": [1],
                            "tags": ["浅蓝", "圆润"],
                        }
                        if selected
                        else None
                    ),
                }
            )
        return {
            "schema_version": RECIPE_ENVELOPE_SCHEMA_VERSION,
            "review_run_id": str(uuid.uuid4()),
            "thread_ref": "summer28-main-conversation",
            "reviewer": "OpenAI Codex conversation",
            "reviewed_at": "2026-08-21T12:00:00+08:00",
            "selection_policy": "仅合并主对话显式 annotation、decision 与 presentation。",
            "source_document": {
                "name": "Summer28.pdf",
                "sha256": "a" * 64,
                "page_count": 16,
            },
            "confirmed_signals": {
                "target_categories": ["杯具"],
                "colors": ["浅蓝"],
                "materials": [],
                "forms": ["圆润"],
                "patterns": [],
                "style_moods": [],
                "functional_features": [],
                "use_scenarios": ["户外"],
                "target_audiences": [],
                "negative_constraints": [],
                "uncertainties": [],
                "confidence": 0.9,
                "evidence": [{"page": 1, "region": "整页", "signal": "浅蓝杯具"}],
                "summary": "测试趋势信号。",
            },
            "trend_filters": self.trend_catalog["trend_keys"],
            "report_id": "summer28-ledger-test",
            "title": "Summer 28 账本测试",
            "subtitle": "Codex 全库视觉审阅",
            "summary": "测试账本到 v4 recipe 的无推断合并。",
            "created_at": "2026-08-21T12:01:00+08:00",
            "comparison_groups": [],
            "analysis_engine": "codex_conversation",
            "external_ai_used": False,
            "embedding_used": False,
            "legacy_context_policy": "reference_only_not_used_for_conclusions",
            "analysis_rubric": {
                "version": "summer28_codex_visual_v1",
                "all_image_policy": "every_current_image",
                "criteria": ["逐实体覆盖全部当前图片。"],
            },
            "expected_library_manifest_sha256": self.snapshot[
                "library_manifest_sha256"
            ],
            "expected_image_manifest_sha256": self.snapshot[
                "image_manifest_sha256"
            ],
            "review_presentations": presentations,
        }

    def test_complete_flow_outputs_builder_compatible_recipe_without_legacy_copy(self) -> None:
        progress = ledger_progress(self.ledger)
        self.assertEqual(progress["entity_states"]["pending"], 3)
        self.assertEqual(progress["asset_states"]["pending"], 3)
        self.assertNotIn("旧名称不得复制", canonical_bytes(self.ledger).decode("utf-8"))

        completed = self._completed_ledger()
        progress = ledger_progress(completed)
        self.assertTrue(progress["ready_for_finalize"])
        self.assertEqual(progress["entity_states"], {"pending": 0, "reviewed": 1, "unreviewable": 2})
        self.assertEqual(progress["asset_states"]["reviewed"], 2)
        self.assertEqual(progress["asset_states"]["unreadable"], 1)

        recipe = finalize_recipe(completed, self._decisions(), self._envelope())
        self.assertEqual(len(recipe["reviews"]), 3)
        selected = next(row for row in recipe["reviews"] if row["decision"] == "selected")
        self.assertEqual(selected["trend_keys"], ["trend-direct"])
        self.assertEqual(selected["report_item"]["priority"], "C")
        self.assertNotIn("visual_observations", selected)

        recipe_path = self.root / "review.json"
        recipe_path.write_bytes(canonical_bytes(recipe))
        report, evidence = build_report(
            review_path=recipe_path,
            product_db_path=self.db_path,
            asset_root=self.asset_root,
        )
        self.assertEqual(report["schema_version"], 4)
        self.assertEqual(len(evidence["review_ledger"]), 3)

    def test_annotation_import_rejects_extra_old_fields_missing_duplicate_and_bad_trend(self) -> None:
        base = self._annotation(
            "product",
            self.product_id,
            review_state="reviewed",
            trend_cues=["trend-direct"],
        )
        cases: list[tuple[str, dict[str, object], str]] = []
        with_old_field = copy.deepcopy(base)
        with_old_field["legacy_context"] = {"name_zh": "旧名称"}
        cases.append(("old field", with_old_field, "旧字段"))
        bad_trend = copy.deepcopy(base)
        bad_trend["trend_cues"] = ["not-in-contract"]
        cases.append(("bad trend", bad_trend, "越界"))
        missing_asset = copy.deepcopy(base)
        missing_asset["asset_reviews"] = missing_asset["asset_reviews"][:-1]
        cases.append(("missing asset", missing_asset, "漏图"))
        duplicate_asset = copy.deepcopy(base)
        duplicate_asset["asset_reviews"] = [
            duplicate_asset["asset_reviews"][0],
            copy.deepcopy(duplicate_asset["asset_reviews"][0]),
        ]
        cases.append(("duplicate asset", duplicate_asset, "重复"))
        with_decision = copy.deepcopy(base)
        with_decision["decision"] = "selected"
        cases.append(("premature decision", with_decision, "decision"))

        for label, annotation, expected in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ManualReviewLedgerError, expected):
                    import_annotations(
                        self.ledger,
                        [annotation],
                        annotation_payload=self._jsonl_payload([annotation]),
                    )

    def test_unreadable_asset_cannot_be_marked_reviewed(self) -> None:
        annotation = self._annotation(
            "candidate_item",
            self.candidate_id,
            review_state="reviewed",
            asset_status="reviewed",
            trend_cues=["trend-direct"],
        )
        with self.assertRaisesRegex(ManualReviewLedgerError, "freeze unreadable"):
            import_annotations(
                self.ledger,
                [annotation],
                annotation_payload=self._jsonl_payload([annotation]),
            )

    def test_duplicate_entity_batches_and_freeze_hash_drift_fail_closed(self) -> None:
        annotation = self._annotation(
            "product",
            self.product_id,
            review_state="reviewed",
            trend_cues=["trend-direct"],
        )
        with self.assertRaisesRegex(ManualReviewLedgerError, "实体重复"):
            import_annotations(
                self.ledger,
                [annotation, copy.deepcopy(annotation)],
                annotation_payload=self._jsonl_payload([annotation, annotation]),
            )
        imported = import_annotations(
            self.ledger,
            [annotation],
            annotation_payload=self._jsonl_payload([annotation]),
        )
        with self.assertRaisesRegex(ManualReviewLedgerError, "已经完成|已导入"):
            import_annotations(
                imported,
                [annotation],
                annotation_payload=self._jsonl_payload([annotation]) + b" ",
            )

        drifted = copy.deepcopy(self.freeze_images)
        drifted[0]["actual"]["sha256"] = "f" * 64
        with self.assertRaisesRegex(ManualReviewLedgerError, "content_sha256"):
            initialize_ledger(
                snapshot_value=self.snapshot,
                snapshot_payload=canonical_bytes(self.snapshot),
                freeze_library_rows=self.freeze_library,
                freeze_library_payload=self._jsonl_payload(self.freeze_library),
                freeze_image_rows=drifted,
                freeze_image_payload=self._jsonl_payload(drifted),
                trend_key_catalog=self.trend_catalog,
            )

    def test_finalize_requires_complete_annotations_decisions_and_presentations(self) -> None:
        with self.assertRaisesRegex(ManualReviewLedgerError, "pending"):
            finalize_recipe(self.ledger, self._decisions(), self._envelope())

        completed = self._completed_ledger()
        with self.assertRaisesRegex(ManualReviewLedgerError, "精确覆盖"):
            finalize_recipe(completed, self._decisions()[:-1], self._envelope())

        envelope = self._envelope()
        envelope["review_presentations"] = envelope["review_presentations"][:-1]
        with self.assertRaisesRegex(ManualReviewLedgerError, "精确覆盖"):
            finalize_recipe(completed, self._decisions(), envelope)

        invalid_priority = self._envelope()
        invalid_priority["review_presentations"][0]["report_item"]["priority"] = "D"
        with self.assertRaisesRegex(ManualReviewLedgerError, "A、B 或 C"):
            finalize_recipe(completed, self._decisions(), invalid_priority)

        decisions = self._decisions()
        next(
            row
            for row in decisions
            if row["entity_kind"] == "candidate_item"
        )["decision"] = "selected"
        with self.assertRaisesRegex(ManualReviewLedgerError, "只能用于 review_state=reviewed"):
            finalize_recipe(completed, decisions, self._envelope())


if __name__ == "__main__":
    unittest.main()
