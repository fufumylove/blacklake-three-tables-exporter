from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import portal_tools.product_matcher.selection_report_store as selection_report_store_module
import scripts.build_matcher_case_selection_report as builder_module
from portal_tools.product_library.candidate_store import create_candidate_item
from portal_tools.product_matcher.store import (
    claim_candidate_for_index,
    claim_product_for_index,
    ensure_matcher_store,
    entity_index_version as owner_entity_index_version,
    save_candidate_profile,
    save_product_profile,
)
from portal_tools.product_matcher.selection_report_store import (
    SelectionReportError,
    canonical_selection_report_bytes,
    normalize_selection_report,
    write_selection_report as store_write_selection_report,
)
from product_library_store import upsert_product
from scripts.build_matcher_case_selection_report import (
    MatcherCaseReportBuildError,
    build_report,
    capture_database_freeze_proof,
    read_entity_index_version,
    verify_report_provenance,
    write_report_output,
)
from scripts.import_trend_selection_report import import_selection_report


class BuildMatcherCaseSelectionReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.product_db = self.root / "product-library.db"
        self.matcher_db = self.root / "product-matcher.db"
        self.review_path = self.root / "review.json"
        self.case_id = "case-ready-001"
        self.candidate_id = str(uuid.uuid4())
        self._create_product_database()
        self.index_version = read_entity_index_version(self.product_db)
        self._create_matcher_database()
        self._write_review()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _create_product_database(self) -> None:
        connection = sqlite3.connect(self.product_db)
        connection.executescript(
            """
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                is_active INTEGER NOT NULL,
                lifecycle_status TEXT NOT NULL
            );
            CREATE TABLE product_search_profiles (
                product_id INTEGER PRIMARY KEY,
                source_hash TEXT NOT NULL,
                model_version TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                index_status TEXT NOT NULL
            );
            CREATE TABLE candidate_items (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL
            );
            CREATE TABLE candidate_search_profiles (
                candidate_id TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                model_version TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                index_status TEXT NOT NULL
            );
            """
        )
        connection.execute(
            "INSERT INTO products(id, is_active, lifecycle_status) VALUES (10, 1, 'sampling')"
        )
        connection.execute(
            """
            INSERT INTO product_search_profiles(
                product_id, source_hash, model_version, prompt_version,
                schema_version, updated_at, index_status
            ) VALUES (10, ?, 'embed-v1', 'product-v1', 1, 100.0, 'ready')
            """,
            ("a" * 64,),
        )
        connection.execute(
            "INSERT INTO candidate_items(id, status) VALUES (?, 'active')",
            (self.candidate_id,),
        )
        connection.execute(
            """
            INSERT INTO candidate_search_profiles(
                candidate_id, source_hash, model_version, prompt_version,
                schema_version, updated_at, index_status
            ) VALUES (?, ?, 'embed-v1', 'candidate-v1', 1, 101.0, 'ready')
            """,
            (self.candidate_id, "b" * 64),
        )
        connection.commit()
        connection.close()

    def _confirmed_signals(self) -> dict[str, object]:
        return {
            "target_categories": ["杯子", "午餐包"],
            "colors": ["粉彩"],
            "materials": [],
            "forms": ["异形"],
            "patterns": ["格纹"],
            "style_moods": ["Natural"],
            "functional_features": [],
            "use_scenarios": ["户外"],
            "target_audiences": [],
            "negative_constraints": [],
            "uncertainties": [],
            "confidence": 0.91,
            "evidence": [{"page": 1, "region": "整页", "signal": "粉彩户外"}],
            "summary": "以粉彩户外和异形造型为主。",
        }

    def _create_matcher_database(self) -> None:
        connection = sqlite3.connect(self.matcher_db)
        connection.executescript(
            """
            CREATE TABLE trend_cases (
                id TEXT PRIMARY KEY,
                original_name TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL,
                page_count INTEGER NOT NULL,
                confirmed_signals_json TEXT NOT NULL,
                vision_model TEXT NOT NULL,
                embedding_model TEXT NOT NULL,
                index_version TEXT NOT NULL
            );
            CREATE TABLE trend_entity_matches (
                case_id TEXT NOT NULL,
                entity_kind TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                rank INTEGER NOT NULL,
                score REAL NOT NULL,
                semantic_score REAL NOT NULL,
                attribute_score REAL NOT NULL,
                category_score REAL NOT NULL,
                lexical_score REAL NOT NULL,
                reasons_json TEXT NOT NULL,
                differences_json TEXT NOT NULL,
                entity_snapshot_json TEXT NOT NULL
            );
            """
        )
        connection.execute(
            """
            INSERT INTO trend_cases(
                id, original_name, sha256, status, page_count,
                confirmed_signals_json, vision_model, embedding_model,
                index_version
            ) VALUES (?, 'Summer 28.pdf', ?, 'ready', 16, ?, 'vision-v1',
                      'embed-v1', ?)
            """,
            (
                self.case_id,
                "c" * 64,
                json.dumps(self._confirmed_signals(), ensure_ascii=False),
                self.index_version,
            ),
        )
        rows = [
            (
                self.case_id,
                "product",
                "10",
                1,
                0.88,
                0.9,
                0.8,
                1.0,
                0.7,
                json.dumps(["整体语义接近。", "品类与户外场景一致。"], ensure_ascii=False),
                json.dumps(["规格仍需确认。"], ensure_ascii=False),
                json.dumps(
                    {"id": 10, "lifecycle_status": "sampling", "name_zh": "粉彩杯"},
                    ensure_ascii=False,
                ),
            ),
            (
                self.case_id,
                "candidate_item",
                self.candidate_id,
                2,
                0.77,
                0.75,
                0.8,
                0.7,
                0.85,
                json.dumps(["格纹直接命中。", "户外使用方向相符。"], ensure_ascii=False),
                json.dumps(
                    ["尺寸待确认。", "材质待确认。", "容量待确认。", "密封性待确认。", "交期待确认。"],
                    ensure_ascii=False,
                ),
                json.dumps(
                    {"id": self.candidate_id, "category_name": "午餐包"},
                    ensure_ascii=False,
                ),
            ),
        ]
        connection.executemany(
            """
            INSERT INTO trend_entity_matches(
                case_id, entity_kind, entity_id, rank, score, semantic_score,
                attribute_score, category_score, lexical_score, reasons_json,
                differences_json, entity_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        connection.commit()
        connection.close()

    def _review(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "report_id": "summer-28-case-report",
            "title": "Summer 28 匹配辅助选品",
            "subtitle": "已完成人工复核",
            "summary": "从指定 ready case 中复核的入选项。",
            "created_at": "2026-08-20T20:00:00+08:00",
            "reviewer": "reviewer-1",
            "reviewed_at": "2026-08-20T19:55:00+08:00",
            "selection_policy": "ranked-results-manual-review-v1",
            "trend_filters": ["粉彩户外", "异形格纹"],
            "items": [
                {
                    "rank": 1,
                    "entity_kind": "product",
                    "entity_id": "10",
                    "position": "A01",
                    "priority": "A",
                    "display_label": "粉彩杯方向",
                    "category_hint": "杯子",
                    "evidence_pages": [1],
                    "trend_keys": ["粉彩户外"],
                    "tags": ["粉彩"],
                },
                {
                    "rank": 2,
                    "entity_kind": "candidate_item",
                    "entity_id": self.candidate_id,
                    "position": "B02",
                    "priority": "B",
                    "display_label": "格纹午餐包方向",
                    "category_hint": "午餐包",
                    "evidence_pages": [1],
                    "trend_keys": ["异形格纹"],
                    "tags": ["格纹"],
                },
            ],
            "comparison_groups": [],
        }

    def _write_review(self, review: dict[str, object] | None = None) -> None:
        self.review_path.write_text(
            json.dumps(review or self._review(), ensure_ascii=False),
            encoding="utf-8",
        )

    def _build(self) -> dict[str, object]:
        return build_report(
            matcher_db_path=self.matcher_db,
            product_db_path=self.product_db,
            case_id=self.case_id,
            review_path=self.review_path,
        )

    def _write_freeze_proof(self, name: str = "freeze-proof.json") -> Path:
        proof = capture_database_freeze_proof(
            matcher_db_path=self.matcher_db,
            product_db_path=self.product_db,
            issued_by="unit-test-maintenance",
            maintenance_mode=True,
            matcher_worker_stopped=True,
        )
        path = self.root / name
        path.write_text(json.dumps(proof, ensure_ascii=False), encoding="utf-8")
        return path

    def test_builds_traceable_v3_without_fixed_item_count(self) -> None:
        matcher_before = hashlib.sha256(self.matcher_db.read_bytes()).hexdigest()
        product_before = hashlib.sha256(self.product_db.read_bytes()).hexdigest()
        report = self._build()

        self.assertEqual(report["schema_version"], 3)
        self.assertEqual(report["selection_method"], "matcher_assisted_manual_review")
        self.assertEqual(len(report["items"]), 2)
        self.assertEqual(report["matcher_provenance"]["match_total"], 2)
        self.assertEqual(
            report["matcher_provenance"]["eligible_totals"],
            {"candidate_item": 1, "sampling": 1, "shipped": 0, "total": 2},
        )
        self.assertEqual(
            report["matcher_provenance"]["case_source_sha256"], "c" * 64
        )
        self.assertRegex(report["matcher_provenance"]["match_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(report["items"][0]["match_ref"]["rank"], 1)
        self.assertEqual(report["items"][0]["reasons"][0], "整体语义接近。")
        self.assertEqual(len(report["items"][1]["differences"]), 5)
        self.assertEqual(normalize_selection_report(report), report)
        self.assertEqual(hashlib.sha256(self.matcher_db.read_bytes()).hexdigest(), matcher_before)
        self.assertEqual(hashlib.sha256(self.product_db.read_bytes()).hexdigest(), product_before)

        output = self.root / "staged-report.json"
        result = write_report_output(report, output_path=output)
        self.assertEqual(output.read_bytes(), canonical_selection_report_bytes(report))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result["item_total"], 2)
        with self.assertRaisesRegex(MatcherCaseReportBuildError, "拒绝覆盖"):
            write_report_output(report, output_path=output)

    def test_staging_output_has_no_post_link_chmod_and_explicit_fsync_warning(self) -> None:
        report = self._build()
        output = self.root / "fsync-warning-report.json"
        original_fsync = os.fsync

        def fail_directory_fsync(descriptor: int) -> None:
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("injected staging directory fsync failure")
            original_fsync(descriptor)

        with mock.patch.object(
            builder_module.os,
            "fsync",
            side_effect=fail_directory_fsync,
        ), mock.patch.object(
            builder_module.os,
            "chmod",
            side_effect=AssertionError("post-link chmod must not run"),
        ):
            result = write_report_output(report, output_path=output)
        self.assertEqual(
            result["status"], "committed_with_durability_warning"
        )
        self.assertIn("fsync", str(result["durability_warning"]))
        self.assertEqual(output.read_bytes(), canonical_selection_report_bytes(report))
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(output.stat().st_nlink, 1)
        self.assertFalse(any(self.root.glob(".fsync-warning-report.json.*.tmp")))

    def test_read_only_index_fingerprint_matches_owner_on_initialized_profiles(self) -> None:
        product_db = self.root / "owner-product-library.db"
        matcher_db = self.root / "owner-matcher.db"
        ensure_matcher_store(product_db, matcher_db)
        product, _ = upsert_product(
            product_db,
            keycode="OWNER-FINGERPRINT",
            name_zh="指纹比对产品",
            lifecycle_status="shipped",
        )
        candidate = create_candidate_item(
            product_db,
            content_hash="e" * 64,
            grouping_kind="single",
        )

        product_claim = claim_product_for_index(product_db)
        self.assertIsNotNone(product_claim)
        save_product_profile(
            product_db,
            product_id=int(product["id"]),
            source_hash="f" * 64,
            structured={"product_type": "杯子"},
            search_text="杯子 户外",
            embedding=[0.1, 0.2],
            image_count=0,
            model_version="owner-embed-v1",
            prompt_version="owner-product-v1",
            claim_token=product_claim["claim_token"],
            claim_source_hash=product_claim["claim_source_hash"],
        )
        candidate_claim = claim_candidate_for_index(product_db)
        self.assertIsNotNone(candidate_claim)
        save_candidate_profile(
            product_db,
            candidate_id=candidate["id"],
            source_hash="a" * 64,
            structured={"product_type": "午餐包"},
            search_text="午餐包 格纹",
            embedding=[0.3, 0.4],
            image_count=0,
            model_version="owner-embed-v1",
            prompt_version="owner-candidate-v1",
            claim_token=candidate_claim["claim_token"],
            claim_source_hash=candidate_claim["claim_source_hash"],
        )
        connection = sqlite3.connect(product_db)
        connection.execute(
            "UPDATE product_search_profiles SET schema_version = 5 WHERE product_id = ?",
            (int(product["id"]),),
        )
        connection.execute(
            "UPDATE candidate_search_profiles SET schema_version = 7 WHERE candidate_id = ?",
            (str(candidate["id"]),),
        )
        connection.commit()
        connection.close()

        self.assertEqual(
            read_entity_index_version(product_db),
            owner_entity_index_version(product_db),
        )

    def test_v3_contract_rejects_tampered_scores_ranks_and_provenance(self) -> None:
        report = self._build()
        invalid_score = copy.deepcopy(report)
        invalid_score["items"][0]["match_ref"]["score"] = 1.01
        with self.assertRaisesRegex(SelectionReportError, "0 到 1"):
            normalize_selection_report(invalid_score)

        duplicate_rank = copy.deepcopy(report)
        duplicate_rank["items"][1]["match_ref"]["rank"] = 1
        with self.assertRaisesRegex(SelectionReportError, "rank 不能重复"):
            normalize_selection_report(duplicate_rank)

        wrong_total = copy.deepcopy(report)
        wrong_total["matcher_provenance"]["eligible_totals"]["total"] = 3
        with self.assertRaisesRegex(SelectionReportError, "分项合计"):
            normalize_selection_report(wrong_total)

        wrong_source = copy.deepcopy(report)
        wrong_source["matcher_provenance"]["case_source_sha256"] = "d" * 64
        with self.assertRaisesRegex(SelectionReportError, "source_document.sha256"):
            normalize_selection_report(wrong_source)

        unsupported_method = copy.deepcopy(report)
        unsupported_method["selection_method"] = "ai_scored_unreviewed"
        with self.assertRaisesRegex(SelectionReportError, "schema v3 selection_method"):
            normalize_selection_report(unsupported_method)

    def test_provenance_revalidation_checks_case_library_match_and_selected_fields(self) -> None:
        report = self._build()
        verified = verify_report_provenance(
            report,
            matcher_db_path=self.matcher_db,
            product_db_path=self.product_db,
        )
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["match_total"], 2)
        self.assertEqual(verified["selected_total"], 2)

        selected_tampers: list[tuple[str, dict[str, object], str]] = []
        wrong_entity = copy.deepcopy(report)
        wrong_entity["items"][0]["entity_id"] = "11"
        selected_tampers.append(("entity", wrong_entity, "实体与 Matcher match"))

        wrong_rank = copy.deepcopy(report)
        wrong_rank["items"] = [wrong_rank["items"][0]]
        wrong_rank["items"][0]["match_ref"]["rank"] = 2
        selected_tampers.append(("rank", wrong_rank, "实体与 Matcher match"))

        for score_field in (
            "score",
            "semantic_score",
            "attribute_score",
            "category_score",
            "lexical_score",
        ):
            changed = copy.deepcopy(report)
            changed["items"][0]["match_ref"][score_field] = 0.01
            selected_tampers.append((score_field, changed, score_field))

        wrong_reasons = copy.deepcopy(report)
        wrong_reasons["items"][0]["reasons"].append("未经 Matcher 记录的理由。")
        selected_tampers.append(("reasons", wrong_reasons, "reasons"))
        wrong_differences = copy.deepcopy(report)
        wrong_differences["items"][0]["differences"].append("未经 Matcher 记录的差异。")
        selected_tampers.append(("differences", wrong_differences, "differences"))

        for label, tampered, error in selected_tampers:
            with self.subTest(field=label), self.assertRaisesRegex(
                MatcherCaseReportBuildError, error
            ):
                verify_report_provenance(
                    tampered,
                    matcher_db_path=self.matcher_db,
                    product_db_path=self.product_db,
                )

        claim_tampers: list[tuple[str, dict[str, object], str]] = []
        wrong_source = copy.deepcopy(report)
        wrong_source["source_document"]["sha256"] = "d" * 64
        wrong_source["matcher_provenance"]["case_source_sha256"] = "d" * 64
        claim_tampers.append(("source", wrong_source, "源文件不一致"))
        for field in ("vision_model", "embedding_model", "index_version"):
            changed = copy.deepcopy(report)
            changed["matcher_provenance"][field] = f"tampered-{field}"
            claim_tampers.append((field, changed, field))
        wrong_totals = copy.deepcopy(report)
        wrong_totals["matcher_provenance"]["eligible_totals"] = {
            "candidate_item": 1,
            "sampling": 2,
            "shipped": 0,
            "total": 3,
        }
        claim_tampers.append(("eligible_totals", wrong_totals, "eligible_totals"))
        wrong_match_total = copy.deepcopy(report)
        wrong_match_total["items"] = [wrong_match_total["items"][0]]
        wrong_match_total["matcher_provenance"]["match_total"] = 1
        claim_tampers.append(("match_total", wrong_match_total, "match_total"))
        wrong_digest = copy.deepcopy(report)
        wrong_digest["matcher_provenance"]["match_digest"] = "d" * 64
        claim_tampers.append(("match_digest", wrong_digest, "match_digest"))
        wrong_signals = copy.deepcopy(report)
        wrong_signals["confirmed_signals"]["summary"] = "被篡改的趋势信号。"
        claim_tampers.append(("confirmed_signals", wrong_signals, "confirmed_signals"))

        for label, tampered, error in claim_tampers:
            with self.subTest(claim=label), self.assertRaisesRegex(
                MatcherCaseReportBuildError, error
            ):
                verify_report_provenance(
                    tampered,
                    matcher_db_path=self.matcher_db,
                    product_db_path=self.product_db,
                )

        connection = sqlite3.connect(self.matcher_db)
        connection.execute(
            "UPDATE trend_entity_matches SET score = 0.66 WHERE case_id = ? AND rank = 1",
            (self.case_id,),
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(MatcherCaseReportBuildError, "match_digest"):
            verify_report_provenance(
                report,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
            )

    def test_v3_import_revalidates_before_runtime_write_and_rejects_tamper(self) -> None:
        report = self._build()
        source_path = self.root / "matcher-report.json"
        source_path.write_bytes(canonical_selection_report_bytes(report))
        runtime_root = self.root / "runtime-reports"
        matcher_before = hashlib.sha256(self.matcher_db.read_bytes()).hexdigest()
        product_before = hashlib.sha256(self.product_db.read_bytes()).hexdigest()

        result = import_selection_report(
            report_json=source_path,
            report_root=runtime_root,
            matcher_db_path=self.matcher_db,
            product_db_path=self.product_db,
            freeze_proof_path=self._write_freeze_proof(),
        )
        self.assertEqual(result["status"], "written")
        self.assertEqual(result["provenance_verification"]["status"], "verified")
        self.assertEqual(
            hashlib.sha256(self.matcher_db.read_bytes()).hexdigest(), matcher_before
        )
        self.assertEqual(
            hashlib.sha256(self.product_db.read_bytes()).hexdigest(), product_before
        )

        missing_db_root = self.root / "missing-db-runtime"
        with self.assertRaisesRegex(SelectionReportError, "必须同时提供"):
            import_selection_report(
                report_json=source_path,
                report_root=missing_db_root,
            )
        self.assertFalse(missing_db_root.exists())

        missing_proof_root = self.root / "missing-proof-runtime"
        with self.assertRaisesRegex(SelectionReportError, "freeze_proof_path"):
            import_selection_report(
                report_json=source_path,
                report_root=missing_proof_root,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
            )
        self.assertFalse(missing_proof_root.exists())

        tampered = copy.deepcopy(report)
        tampered["items"][0]["match_ref"]["attribute_score"] = 0.01
        tampered_path = self.root / "tampered-matcher-report.json"
        tampered_path.write_bytes(canonical_selection_report_bytes(tampered))
        tampered_root = self.root / "tampered-runtime"
        with self.assertRaisesRegex(SelectionReportError, "attribute_score"):
            import_selection_report(
                report_json=tampered_path,
                report_root=tampered_root,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
                freeze_proof_path=self._write_freeze_proof("tampered-proof.json"),
            )
        self.assertFalse(
            (tampered_root / f"{report['report_id']}.json").exists()
        )

        drift_root = self.root / "drifted-runtime"

        def drift_before_locked_guard(*args: object, **kwargs: object) -> object:
            connection = sqlite3.connect(self.matcher_db)
            connection.execute(
                "UPDATE trend_cases SET status = 'matching' WHERE id = ?",
                (self.case_id,),
            )
            connection.commit()
            connection.close()
            return store_write_selection_report(*args, **kwargs)

        with mock.patch(
            "scripts.import_trend_selection_report.write_selection_report",
            side_effect=drift_before_locked_guard,
        ), self.assertRaisesRegex(SelectionReportError, "freeze proof|ready"):
            import_selection_report(
                report_json=source_path,
                report_root=drift_root,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
                freeze_proof_path=self._write_freeze_proof("drift-proof.json"),
            )
        self.assertFalse((drift_root / f"{report['report_id']}.json").exists())

    def test_build_and_import_require_ready_profiles_to_cover_every_eligible_entity(self) -> None:
        report = self._build()
        source_path = self.root / "coverage-report.json"
        source_path.write_bytes(canonical_selection_report_bytes(report))
        connection = sqlite3.connect(self.product_db)
        connection.execute(
            "INSERT INTO products(id, is_active, lifecycle_status) VALUES (11, 1, 'shipped')"
        )
        connection.commit()
        connection.close()

        with self.assertRaisesRegex(
            MatcherCaseReportBuildError,
            "正式产品 ready profile 未精确覆盖 eligible.*missing=1",
        ):
            self._build()
        missing_root = self.root / "missing-profile-runtime"
        with self.assertRaisesRegex(
            SelectionReportError,
            "正式产品 ready profile 未精确覆盖 eligible.*missing=1",
        ):
            import_selection_report(
                report_json=source_path,
                report_root=missing_root,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
                freeze_proof_path=self._write_freeze_proof(
                    "missing-profile-proof.json"
                ),
            )
        self.assertFalse((missing_root / f"{report['report_id']}.json").exists())

        connection = sqlite3.connect(self.product_db)
        connection.execute("DELETE FROM products WHERE id = 11")
        connection.execute(
            "UPDATE candidate_search_profiles SET index_status = 'failed' WHERE candidate_id = ?",
            (self.candidate_id,),
        )
        connection.commit()
        connection.close()

        with self.assertRaisesRegex(
            MatcherCaseReportBuildError,
            "候选素材 ready profile 未精确覆盖 eligible.*failed=1",
        ):
            self._build()
        failed_root = self.root / "failed-profile-runtime"
        with self.assertRaisesRegex(
            SelectionReportError,
            "候选素材 ready profile 未精确覆盖 eligible.*failed=1",
        ):
            import_selection_report(
                report_json=source_path,
                report_root=failed_root,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
                freeze_proof_path=self._write_freeze_proof(
                    "failed-profile-proof.json"
                ),
            )
        self.assertFalse((failed_root / f"{report['report_id']}.json").exists())

    def test_wal_writer_during_guard_invalidates_freeze_proof_and_prevents_commit(self) -> None:
        report = self._build()
        source_path = self.root / "wal-report.json"
        source_path.write_bytes(canonical_selection_report_bytes(report))
        for database in (self.matcher_db, self.product_db):
            connection = sqlite3.connect(database)
            self.assertEqual(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
            connection.close()
        proof_path = self._write_freeze_proof("wal-freeze-proof.json")
        runtime_root = self.root / "wal-runtime"
        original_write_audit = selection_report_store_module._write_audit_event
        writer_committed = False

        def write_audit_after_wal_drift(*args: object, **kwargs: object) -> object:
            nonlocal writer_committed
            writer = sqlite3.connect(self.matcher_db, timeout=5)
            writer.execute(
                "UPDATE trend_cases SET status = 'matching' WHERE id = ?",
                (self.case_id,),
            )
            writer.commit()
            writer.close()
            writer_committed = True
            return original_write_audit(*args, **kwargs)

        with mock.patch(
            "portal_tools.product_matcher.selection_report_store._write_audit_event",
            side_effect=write_audit_after_wal_drift,
        ), self.assertRaisesRegex(SelectionReportError, "freeze proof|ready"):
            import_selection_report(
                report_json=source_path,
                report_root=runtime_root,
                matcher_db_path=self.matcher_db,
                product_db_path=self.product_db,
                freeze_proof_path=proof_path,
            )

        self.assertTrue(writer_committed)
        self.assertFalse((runtime_root / f"{report['report_id']}.json").exists())
        self.assertFalse(
            any(
                (runtime_root / "_revisions" / report["report_id"]).glob(
                    "*/audit.json"
                )
            )
        )

    def test_builder_fails_closed_on_case_index_and_review_identity_drift(self) -> None:
        connection = sqlite3.connect(self.matcher_db)
        connection.execute(
            "UPDATE trend_cases SET status = 'matching' WHERE id = ?", (self.case_id,)
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(MatcherCaseReportBuildError, "ready"):
            self._build()

        connection = sqlite3.connect(self.matcher_db)
        connection.execute(
            "UPDATE trend_cases SET status = 'ready', index_version = 'stale' WHERE id = ?",
            (self.case_id,),
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(MatcherCaseReportBuildError, "index_version"):
            self._build()

        connection = sqlite3.connect(self.matcher_db)
        connection.execute(
            "UPDATE trend_cases SET index_version = ? WHERE id = ?",
            (self.index_version, self.case_id),
        )
        connection.commit()
        connection.close()
        review = self._review()
        review["items"][0]["entity_id"] = "11"
        self._write_review(review)
        with self.assertRaisesRegex(MatcherCaseReportBuildError, "rank 与实体不一致"):
            self._build()


if __name__ == "__main__":
    unittest.main()
