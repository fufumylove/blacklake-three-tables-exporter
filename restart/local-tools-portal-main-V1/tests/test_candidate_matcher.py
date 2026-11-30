from __future__ import annotations

import hashlib
import io
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from flask import Flask
from PIL import Image

from portal_tools.product_library.candidate_store import (
    add_candidate_asset,
    add_candidate_source,
    add_candidate_tag,
    claim_candidate_for_index as claim_candidate_record_for_index,
    create_candidate_blob,
    create_candidate_item,
    get_candidate_item,
    recover_stale_candidate_index_claims,
    save_candidate_profile as save_candidate_record_profile,
)
from portal_tools.product_matcher.ai import CANDIDATE_PROFILE_PROMPT_VERSION
from portal_tools.product_matcher.ai import OpenAIProductMatcherAI
from portal_tools.product_matcher.routes import (
    ProductMatcherRouteDeps,
    register_product_matcher_routes,
)
from portal_tools.product_matcher.service import (
    ProductMatcherService,
    ProductMatcherWorker,
    _signal_text,
    rank_entities,
)
from portal_tools.product_matcher.store import (
    claim_case,
    claim_product_for_index,
    confirm_case,
    create_case,
    entity_index_version,
    ensure_matcher_store,
    fail_case,
    get_case,
    list_matches,
    matcher_stats,
    mark_candidate_index_failed,
    mark_product_index_failed,
    recover_stale_claims,
    save_case_analysis,
    save_matches,
    search_candidate_fts,
)
from product_library_store import (
    add_asset,
    create_category,
    get_asset,
    get_product,
    list_assets,
    upsert_product,
)


class CandidateMatcherAI:
    vision_model = "candidate-test-vision"
    embedding_model = "candidate-test-embedding"

    def __init__(self) -> None:
        self.profile_order: list[str] = []
        self.candidate_image_batches: list[list[Path]] = []

    @staticmethod
    def _profile() -> dict[str, object]:
        return {
            "image_description": "绿色圆柱形户外杯",
            "product_type": "杯子",
            "category_suggestion": "杯子",
            "category_confidence": 0.9,
            "category_evidence": ["图片可见圆柱形杯身"],
            "materials": ["不锈钢"],
            "colors": ["绿色"],
            "shapes": ["圆柱形"],
            "patterns": [],
            "styles": ["户外"],
            "features": ["便携"],
            "use_scenarios": ["户外"],
            "audiences": ["成人"],
            "keywords_zh": ["水杯"],
            "keywords_en": ["cup"],
        }

    def profile_product(self, product, image_paths):
        self.profile_order.append("product")
        return self._profile()

    def profile_candidate(self, image_paths):
        self.profile_order.append("candidate")
        self.candidate_image_batches.append(list(image_paths))
        return self._profile()

    def analyze_trend(self, *, page_paths, page_texts):
        return self.signals()

    def embed_text(self, text):
        normalized = str(text).casefold()
        return [
            float("杯" in normalized or "cup" in normalized),
            float("绿色" in normalized),
            1.0,
        ]

    @staticmethod
    def signals() -> dict[str, object]:
        return {
            "target_categories": ["杯子"],
            "colors": ["绿色"],
            "materials": ["不锈钢"],
            "forms": ["圆柱形"],
            "patterns": [],
            "style_moods": ["户外"],
            "functional_features": ["便携"],
            "use_scenarios": ["户外"],
            "target_audiences": ["成人"],
            "negative_constraints": ["一次性"],
            "evidence": [{"page": 1, "region": "产品", "signal": "绿色户外杯"}],
            "confidence": 0.9,
            "uncertainties": [],
            "summary": "绿色户外不锈钢杯",
        }


class CandidateMatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.product_db = self.root / "product-library.db"
        self.matcher_db = self.root / "matcher.db"
        self.assets = self.root / "assets"
        self.state = self.root / "matcher-state"
        self.assets.mkdir()
        ensure_matcher_store(self.product_db, self.matcher_db)
        self.category = create_category(self.product_db, name="杯子", aliases="水杯,cup")
        self.ai = CandidateMatcherAI()
        self.service = ProductMatcherService(
            product_db_path=self.product_db,
            matcher_db_path=self.matcher_db,
            product_asset_dir=self.assets,
            matcher_state_dir=self.state,
            ai=self.ai,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _candidate(self, marker: str, color: tuple[int, int, int] = (30, 160, 90)):
        relative = Path("candidate-blobs") / f"{marker}.png"
        path = self.assets / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (80, 120), color).save(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        blob = create_candidate_blob(
            self.product_db,
            sha256=digest,
            stored_relpath=relative.as_posix(),
            mimetype="image/png",
            size_bytes=path.stat().st_size,
            width=80,
            height=120,
        )
        candidate = create_candidate_item(
            self.product_db,
            content_hash=digest,
            category_id=int(self.category["id"]),
            category_source="manual",
            category_confidence=1.0,
            category_evidence=["人工确认"],
        )
        asset = add_candidate_asset(
            self.product_db,
            candidate_id=candidate["id"],
            blob_sha256=blob["sha256"],
            original_name=f"SECRET_FILENAME_{marker}_GREEN_CUP.png",
        )
        add_candidate_source(
            self.product_db,
            candidate_id=candidate["id"],
            source_type="folder",
            source_ref=f"collection/{marker}",
            original_name=f"来源_{marker}.png",
            metadata={"owner": "测试整理人"},
        )
        add_candidate_tag(
            self.product_db,
            candidate_id=candidate["id"],
            tag_type="style",
            tag_value="户外",
            source="manual",
            confidence=1.0,
            evidence=["人工标签"],
        )
        return candidate, asset

    def _product(self, keycode: str):
        product, _ = upsert_product(
            self.product_db,
            keycode=keycode,
            name_zh="绿色户外杯",
            material="不锈钢",
            lifecycle_status="shipped",
            category_id=int(self.category["id"]),
            category_source="manual",
        )
        return product

    def _case_ready_for_matching(self) -> dict[str, object]:
        case = create_case(
            self.matcher_db,
            original_name="trend.png",
            stored_relpath="cases/not-needed.png",
            sha256="a" * 64,
            size_bytes=1,
            mimetype="image/png",
            vision_model=self.ai.vision_model,
            embedding_model=self.ai.embedding_model,
        )
        analysis_claim = claim_case(self.matcher_db, status="queued")
        self.assertIsNotNone(analysis_claim)
        save_case_analysis(
            self.matcher_db,
            case_id=str(analysis_claim["id"]),
            page_count=1,
            extracted_text="",
            signals=self.ai.signals(),
            warnings=[],
            claim_token=analysis_claim["claim_token"],
        )
        confirm_case(
            self.matcher_db,
            case_id=str(case["id"]),
            signals=self.ai.signals(),
        )
        claimed = claim_case(self.matcher_db, status="queued_matching")
        self.assertIsNotNone(claimed)
        return claimed or {}

    def _route_client(self, token: str = "m" * 40):
        app = Flask(__name__)
        register_product_matcher_routes(
            app,
            ProductMatcherRouteDeps(
                service=self.service,
                worker=ProductMatcherWorker(self.service),
                token=token,
                allow_insecure_localhost=True,
                get_product=get_product,
                get_asset=get_asset,
                list_assets=list_assets,
                asset_path=lambda value: self.assets
                / str(value.get("stored_relpath") or ""),
            ),
        )
        return app.test_client(), {"Authorization": f"Bearer {token}"}

    def test_chinese_upload_names_preserve_whitelisted_suffix(self) -> None:
        for filename in ("趋势.pdf", "趋势.PPTX", "趋势.docx", "趋势表.xlsx"):
            with self.subTest(filename=filename):
                case = self.service.create_case_from_upload(
                    filename=filename,
                    stream=io.BytesIO(b"non-empty-test-document"),
                )
                self.assertEqual(case["original_name"], filename)
                self.assertTrue(
                    str(case["stored_relpath"]).endswith(Path(filename).suffix.lower())
                )

    def test_empty_or_negative_only_confirmation_is_rejected_without_queueing(self) -> None:
        case = create_case(
            self.matcher_db,
            original_name="trend.png",
            stored_relpath="cases/not-needed.png",
            sha256="c" * 64,
            size_bytes=1,
            mimetype="image/png",
            vision_model=self.ai.vision_model,
            embedding_model=self.ai.embedding_model,
        )
        claim = claim_case(self.matcher_db, status="queued")
        save_case_analysis(
            self.matcher_db,
            case_id=str(case["id"]),
            page_count=1,
            extracted_text="",
            signals=self.ai.signals(),
            warnings=[],
            claim_token=claim["claim_token"],
        )
        with self.assertRaises(ValueError):
            confirm_case(self.matcher_db, case_id=str(case["id"]), signals={})

        client, headers = self._route_client()
        empty = client.post(
            f"/api/product-matcher/cases/{case['id']}/confirm",
            headers=headers,
            json={"signals": {}},
        )
        negative_only = client.post(
            f"/api/product-matcher/cases/{case['id']}/confirm",
            headers=headers,
            json={"signals": {"negative_constraints": ["一次性"]}},
        )
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(negative_only.status_code, 400)
        self.assertEqual(get_case(self.matcher_db, str(case["id"]))["status"], "awaiting_confirmation")

    def test_stale_analysis_worker_cannot_save_or_fail_new_claim(self) -> None:
        case = create_case(
            self.matcher_db,
            original_name="analysis.pdf",
            stored_relpath="analysis.pdf",
            sha256="d" * 64,
            size_bytes=1,
            mimetype="application/pdf",
            vision_model=self.ai.vision_model,
            embedding_model=self.ai.embedding_model,
        )
        first = claim_case(self.matcher_db, status="queued")
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            connection.execute(
                "UPDATE trend_cases SET claimed_at = 1 WHERE id = ?", (str(case["id"]),)
            )
            connection.commit()
        recover_stale_claims(self.product_db, self.matcher_db, older_than=60)
        second = claim_case(self.matcher_db, status="queued")
        self.assertNotEqual(first["claim_token"], second["claim_token"])

        stale_save = save_case_analysis(
            self.matcher_db,
            case_id=str(case["id"]),
            page_count=1,
            extracted_text="stale",
            signals=self.ai.signals(),
            warnings=[],
            claim_token=first["claim_token"],
        )
        stale_fail = fail_case(
            self.matcher_db,
            str(case["id"]),
            "stale failure",
            claim_token=first["claim_token"],
            expected_status="analyzing",
        )
        self.assertTrue(stale_save["stale"])
        self.assertTrue(stale_fail["stale"])
        self.assertEqual(stale_fail["claim_token"], second["claim_token"])

        current = save_case_analysis(
            self.matcher_db,
            case_id=str(case["id"]),
            page_count=2,
            extracted_text="current",
            signals=self.ai.signals(),
            warnings=[],
            claim_token=second["claim_token"],
        )
        after_ready_fail = fail_case(
            self.matcher_db,
            str(case["id"]),
            "late stale failure",
            claim_token=first["claim_token"],
            expected_status="analyzing",
        )
        self.assertFalse(current["stale"])
        self.assertEqual(after_ready_fail["status"], "awaiting_confirmation")
        self.assertTrue(after_ready_fail["stale"])

    def test_stale_matching_worker_cannot_save_or_fail_new_claim(self) -> None:
        first = self._case_ready_for_matching()
        case_id = str(first["id"])
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            connection.execute(
                "UPDATE trend_cases SET claimed_at = 1 WHERE id = ?", (case_id,)
            )
            connection.commit()
        recover_stale_claims(self.product_db, self.matcher_db, older_than=60)
        second = claim_case(self.matcher_db, status="queued_matching")
        self.assertNotEqual(first["claim_token"], second["claim_token"])

        stale_save = save_matches(
            self.matcher_db,
            case_id=case_id,
            matches=[],
            index_version="stale",
            claim_token=first["claim_token"],
        )
        stale_fail = fail_case(
            self.matcher_db,
            case_id,
            "stale failure",
            claim_token=first["claim_token"],
            expected_status="matching",
        )
        self.assertTrue(stale_save["stale"])
        self.assertTrue(stale_fail["stale"])
        self.assertEqual(stale_fail["claim_token"], second["claim_token"])

        current = save_matches(
            self.matcher_db,
            case_id=case_id,
            matches=[],
            index_version="current",
            claim_token=second["claim_token"],
        )
        after_ready_fail = fail_case(
            self.matcher_db,
            case_id,
            "late stale failure",
            claim_token=first["claim_token"],
            expected_status="matching",
        )
        self.assertFalse(current["stale"])
        self.assertEqual(after_ready_fail["status"], "ready")
        self.assertTrue(after_ready_fail["stale"])

    def test_match_storage_rejects_negative_product_and_non_uuid_candidate_ids(self) -> None:
        case = self._case_ready_for_matching()
        common = {
            "score": 0.5,
            "semantic_score": 0.5,
            "attribute_score": 0.5,
            "category_score": 0.5,
            "lexical_score": 0.5,
        }
        with self.assertRaises(ValueError):
            save_matches(
                self.matcher_db,
                case_id=str(case["id"]),
                matches=[{**common, "entity_kind": "product", "entity_id": "-1"}],
                index_version="invalid",
                claim_token=case["claim_token"],
            )
        with self.assertRaises(ValueError):
            save_matches(
                self.matcher_db,
                case_id=str(case["id"]),
                matches=[
                    {
                        **common,
                        "entity_kind": "candidate_item",
                        "entity_id": "-1",
                    }
                ],
                index_version="invalid",
                claim_token=case["claim_token"],
            )
        self.assertEqual(get_case(self.matcher_db, str(case["id"]))["status"], "matching")

    def test_disabled_worker_leaves_candidate_pending_and_processes_zero(self) -> None:
        candidate, _ = self._candidate("disabled")
        worker = ProductMatcherWorker(self.service)

        worker.start()
        worker.wake()

        refreshed = get_candidate_item(self.product_db, candidate["id"])
        self.assertEqual(refreshed["search_profile"]["index_status"], "pending")
        self.assertEqual(self.ai.profile_order, [])
        self.assertFalse(worker.health()["enabled"])

    def test_product_and_candidate_index_claims_alternate_fairly(self) -> None:
        self._product("P-FAIR-1")
        self._product("P-FAIR-2")
        first, _ = self._candidate("fair-one")
        second, _ = self._candidate("fair-two", (20, 140, 70))

        self.assertTrue(self.service.process_once())
        self.assertTrue(self.service.process_once())
        self.assertTrue(self.service.process_once())
        self.assertTrue(self.service.process_once())

        self.assertEqual(
            self.ai.profile_order,
            ["product", "candidate", "product", "candidate"],
        )
        for candidate in (first, second):
            refreshed = get_candidate_item(self.product_db, candidate["id"])
            profile = refreshed["search_profile"]
            self.assertEqual(profile["index_status"], "ready")
            self.assertNotIn("SECRET_FILENAME", profile["search_text"])
            self.assertNotIn("来源_", profile["search_text"])
            self.assertIn("户外", profile["search_text"])
            self.assertIn("cup", profile["search_text"])
        self.assertEqual(len(self.ai.candidate_image_batches), 2)

    def test_candidate_index_save_is_stale_when_tags_change_after_claim(self) -> None:
        candidate, _ = self._candidate("cas")
        original_profile = self.ai.profile_candidate
        mutated = False

        def profile_and_mutate(image_paths):
            nonlocal mutated
            if not mutated:
                mutated = True
                add_candidate_tag(
                    self.product_db,
                    candidate_id=candidate["id"],
                    tag_type="color",
                    tag_value="绿色",
                    source="manual",
                    confidence=1.0,
                    evidence=["索引认领后的人工修订"],
                )
            return original_profile(image_paths)

        self.ai.profile_candidate = profile_and_mutate
        self.assertTrue(self.service.process_once())
        stale = get_candidate_item(self.product_db, candidate["id"])
        self.assertEqual(stale["search_profile"]["index_status"], "pending")

        self.ai.profile_candidate = original_profile
        self.assertTrue(self.service.process_once())
        ready = get_candidate_item(self.product_db, candidate["id"])
        self.assertEqual(ready["search_profile"]["index_status"], "ready")
        self.assertIn("绿色", ready["search_profile"]["search_text"])

    def test_stale_candidate_failure_cannot_cancel_new_worker_claim(self) -> None:
        candidate, _ = self._candidate("candidate-fail-cas")
        first_claim = claim_candidate_record_for_index(self.product_db)
        self.assertEqual(first_claim["id"], candidate["id"])
        with closing(sqlite3.connect(self.product_db)) as connection:
            connection.execute(
                "UPDATE candidate_search_profiles SET claimed_at = 1 WHERE candidate_id = ?",
                (str(candidate["id"]),),
            )
            connection.commit()
        recover_stale_candidate_index_claims(self.product_db, older_than=60)
        second_claim = claim_candidate_record_for_index(self.product_db)
        self.assertNotEqual(first_claim["claim_token"], second_claim["claim_token"])

        stale = mark_candidate_index_failed(
            self.product_db,
            candidate["id"],
            "旧 worker 失败",
            claim_token=first_claim["claim_token"],
            claim_source_hash=first_claim["claim_source_hash"],
        )

        self.assertTrue(stale["stale"])
        current = get_candidate_item(self.product_db, candidate["id"])
        self.assertEqual(current["search_profile"]["index_status"], "processing")
        self.assertEqual(current["search_profile"]["claim_token"], second_claim["claim_token"])
        self.service.process_candidate_index(second_claim)
        self.assertEqual(
            get_candidate_item(self.product_db, candidate["id"])["search_profile"]["index_status"],
            "ready",
        )

    def test_stale_product_failure_cannot_cancel_new_worker_claim(self) -> None:
        product = self._product("P-FAIL-CAS")
        first_claim = claim_product_for_index(self.product_db)
        self.assertEqual(first_claim["id"], product["id"])
        with closing(sqlite3.connect(self.product_db)) as connection:
            connection.execute(
                "UPDATE product_search_profiles SET claimed_at = 1 WHERE product_id = ?",
                (int(product["id"]),),
            )
            connection.commit()
        recover_stale_claims(self.product_db, self.matcher_db, older_than=60)
        second_claim = claim_product_for_index(self.product_db)
        self.assertNotEqual(first_claim["claim_token"], second_claim["claim_token"])

        stale = mark_product_index_failed(
            self.product_db,
            int(product["id"]),
            "旧 worker 失败",
            claim_token=first_claim["claim_token"],
            claim_source_hash=first_claim["claim_source_hash"],
        )

        self.assertTrue(stale["stale"])
        with closing(sqlite3.connect(self.product_db)) as connection:
            row = connection.execute(
                "SELECT index_status, claim_token FROM product_search_profiles WHERE product_id = ?",
                (int(product["id"]),),
            ).fetchone()
        self.assertEqual(row, ("processing", second_claim["claim_token"]))
        self.service.process_product_index(second_claim)
        with closing(sqlite3.connect(self.product_db)) as connection:
            status = connection.execute(
                "SELECT index_status FROM product_search_profiles WHERE product_id = ?",
                (int(product["id"]),),
            ).fetchone()[0]
        self.assertEqual(status, "ready")

    def test_category_name_and_aliases_participate_in_candidate_claim_cas(self) -> None:
        candidate, _ = self._candidate("category-cas")
        first_claim = claim_candidate_record_for_index(self.product_db)
        with closing(sqlite3.connect(self.product_db)) as connection:
            connection.execute(
                "UPDATE product_categories SET name = ?, aliases_json = ? WHERE id = ?",
                ("随行杯", '["travel mug"]', int(self.category["id"])),
            )
            connection.commit()
        stale = save_candidate_record_profile(
            self.product_db,
            candidate_id=candidate["id"],
            source_hash=first_claim["claim_source_hash"],
            structured={},
            search_text="旧品类",
            embedding=[1.0],
            image_count=1,
            model_version="test",
            prompt_version=CANDIDATE_PROFILE_PROMPT_VERSION,
            claim_token=first_claim["claim_token"],
            claim_source_hash=first_claim["claim_source_hash"],
        )
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["index_status"], "pending")
        second_claim = claim_candidate_record_for_index(self.product_db)
        self.assertNotEqual(first_claim["claim_source_hash"], second_claim["claim_source_hash"])

    def test_candidate_and_product_are_ranked_in_one_snapshot(self) -> None:
        product = self._product("P-MIXED")
        candidate, _ = self._candidate("mixed")
        while self.service.process_once():
            pass
        case = self._case_ready_for_matching()

        self.service.process_case_matching(case)

        completed = get_case(self.matcher_db, str(case["id"]))
        matches, total = list_matches(self.matcher_db, case_id=str(case["id"]), limit=30)
        self.assertEqual(completed["status"], "ready")
        self.assertTrue(completed["index_version"].startswith("entity-v2:p1:c1:"))
        self.assertEqual(total, 2)
        self.assertEqual(
            {item["entity_kind"] for item in matches},
            {"product", "candidate_item"},
        )
        product_match = next(item for item in matches if item["entity_kind"] == "product")
        candidate_match = next(
            item for item in matches if item["entity_kind"] == "candidate_item"
        )
        self.assertEqual(product_match["product_id"], int(product["id"]))
        self.assertEqual(product_match["product"]["keycode"], "P-MIXED")
        self.assertNotIn("product_id", candidate_match)
        self.assertEqual(candidate_match["entity_id"], str(candidate["id"]))
        self.assertEqual(candidate_match["candidate_item"]["category_name"], "杯子")
        self.assertIn("cup", candidate_match["candidate_item"]["category_aliases"])
        self.assertTrue(candidate_match["candidate_item"]["tags"])
        self.assertTrue(candidate_match["candidate_item"]["sources"])
        self.assertTrue(candidate_match["candidate_item"]["thumbnail_url"])
        for forbidden in (
            "keycode",
            "name",
            "name_zh",
            "name_en",
            "lifecycle_status",
            "stage",
            "product_id",
        ):
            self.assertNotIn(forbidden, candidate_match["candidate_item"])

        page, page_total = list_matches(
            self.matcher_db,
            case_id=str(case["id"]),
            limit=1,
            offset=1,
        )
        self.assertEqual((len(page), page_total), (1, 2))
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            created_before = connection.execute(
                "SELECT created_at FROM trend_entity_matches WHERE case_id = ? ORDER BY rank",
                (str(case["id"]),),
            ).fetchall()
            stored_entity_kinds = {
                row[0]
                for row in connection.execute(
                    "SELECT entity_kind FROM trend_entity_matches WHERE case_id = ?",
                    (str(case["id"]),),
                ).fetchall()
            }
            updated_before = connection.execute(
                "SELECT updated_at FROM trend_cases WHERE id = ?", (str(case["id"]),)
            ).fetchone()[0]
        self.assertEqual(stored_entity_kinds, {"product", "candidate_item"})
        save_matches(
            self.matcher_db,
            case_id=str(case["id"]),
            matches=matches,
            index_version=str(completed["index_version"]),
            claim_token="idempotent-replay-does-not-require-an-active-claim",
        )
        replay, replay_total = list_matches(self.matcher_db, case_id=str(case["id"]))
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            created_after = connection.execute(
                "SELECT created_at FROM trend_entity_matches WHERE case_id = ? ORDER BY rank",
                (str(case["id"]),),
            ).fetchall()
            updated_after = connection.execute(
                "SELECT updated_at FROM trend_cases WHERE id = ?", (str(case["id"]),)
            ).fetchone()[0]
        self.assertEqual(replay_total, 2)
        self.assertEqual(created_after, created_before)
        self.assertEqual(updated_after, updated_before)
        self.assertEqual(
            [(item["entity_kind"], item["entity_id"]) for item in replay],
            [(item["entity_kind"], item["entity_id"]) for item in matches],
        )
        self.assertIn(str(candidate["id"]), search_candidate_fts(self.product_db, ["杯子"]))
        self.assertIn(str(candidate["id"]), search_candidate_fts(self.product_db, ["cup"]))
        stats = matcher_stats(self.product_db, self.matcher_db)
        self.assertEqual(stats["candidate_index_ready"], 1)

    def test_model_change_queues_both_entity_kinds_and_blocks_old_profiles(self) -> None:
        product = self._product("P-MODEL")
        candidate, _ = self._candidate("model")
        while self.service.process_once():
            pass
        case = self._case_ready_for_matching()
        self.ai.vision_model = "candidate-test-vision-v2"
        self.ai.embedding_model = "candidate-test-embedding-v2"

        self.service.process_case_matching(case)

        failed = get_case(self.matcher_db, str(case["id"]))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("索引尚未重建完成", failed["error_message"])
        with closing(sqlite3.connect(self.product_db)) as connection:
            product_status = connection.execute(
                "SELECT index_status FROM product_search_profiles WHERE product_id = ?",
                (int(product["id"]),),
            ).fetchone()[0]
        self.assertEqual(product_status, "pending")
        self.assertEqual(
            get_candidate_item(self.product_db, candidate["id"])["search_profile"]["index_status"],
            "pending",
        )

        self.assertTrue(self.service.process_once())
        self.assertTrue(self.service.process_once())
        current_model = f"{self.ai.vision_model}|{self.ai.embedding_model}"
        with closing(sqlite3.connect(self.product_db)) as connection:
            product_profile = connection.execute(
                """
                SELECT index_status, model_version FROM product_search_profiles
                WHERE product_id = ?
                """,
                (int(product["id"]),),
            ).fetchone()
        candidate_profile = get_candidate_item(self.product_db, candidate["id"])["search_profile"]
        self.assertEqual(product_profile, ("ready", current_model))
        self.assertEqual(candidate_profile["index_status"], "ready")
        self.assertEqual(candidate_profile["model_version"], current_model)

    def test_matching_retries_when_entity_index_version_changes_mid_read(self) -> None:
        self._product("P-VERSION-RACE")
        while self.service.process_once():
            pass
        case = self._case_ready_for_matching()

        with mock.patch(
            "portal_tools.product_matcher.service.entity_index_version",
            side_effect=["old", "changed", "stable", "stable"],
        ) as version:
            self.service.process_case_matching(case)

        completed = get_case(self.matcher_db, str(case["id"]))
        self.assertEqual(completed["status"], "ready")
        self.assertEqual(completed["index_version"], "stable")
        self.assertEqual(version.call_count, 4)

    def test_entity_index_version_changes_on_same_source_rebuild_timestamp(self) -> None:
        product = self._product("P-VERSION-ABA")
        candidate, _ = self._candidate("version-aba")
        while self.service.process_once():
            pass
        original = entity_index_version(self.product_db)
        with closing(sqlite3.connect(self.product_db)) as connection:
            connection.execute(
                "UPDATE product_search_profiles SET updated_at = updated_at + 1 WHERE product_id = ?",
                (int(product["id"]),),
            )
            connection.commit()
        product_rebuilt = entity_index_version(self.product_db)
        with closing(sqlite3.connect(self.product_db)) as connection:
            connection.execute(
                """
                UPDATE candidate_search_profiles SET updated_at = updated_at + 1
                WHERE candidate_id = ?
                """,
                (str(candidate["id"]),),
            )
            connection.commit()
        candidate_rebuilt = entity_index_version(self.product_db)
        self.assertNotEqual(original, product_rebuilt)
        self.assertNotEqual(product_rebuilt, candidate_rebuilt)

    def test_rank_entity_kind_and_stage_do_not_change_score(self) -> None:
        common = {
            "category_name": "杯子",
            "structured": CandidateMatcherAI._profile(),
            "embedding": [1.0, 1.0, 1.0],
            "search_text": "杯子 绿色 不锈钢 圆柱形 户外 便携",
        }
        ranked = rank_entities(
            signals=self.ai.signals(),
            query_embedding=[1.0, 1.0, 1.0],
            entities=[
                {
                    **common,
                    "id": 1,
                    "entity_kind": "product",
                    "entity_id": "1",
                    "keycode": "P-EQUAL",
                    "lifecycle_status": "shipped",
                },
                {
                    **common,
                    "id": "00000000-0000-4000-8000-000000000001",
                    "entity_kind": "candidate_item",
                    "entity_id": "00000000-0000-4000-8000-000000000001",
                    "assets": [],
                    "tags": [],
                    "sources": [],
                },
            ],
        )
        self.assertEqual(ranked[0]["score"], ranked[1]["score"])
        for item in ranked:
            expected = (
                item["semantic_score"] * 0.50
                + item["attribute_score"] * 0.25
                + item["category_score"] * 0.15
                + item["lexical_score"] * 0.10
            )
            self.assertAlmostEqual(item["score"], expected, places=6)

        alias_ranked = rank_entities(
            signals={**self.ai.signals(), "target_categories": ["cup"]},
            query_embedding=[0.0],
            entities=[
                {
                    "id": "00000000-0000-4000-8000-000000000002",
                    "entity_kind": "candidate_item",
                    "entity_id": "00000000-0000-4000-8000-000000000002",
                    "category_name": "杯子",
                    "category_aliases": ["cup"],
                    "structured": {},
                    "embedding": [0.0],
                    "search_text": "cup",
                    "assets": [],
                    "tags": [],
                    "sources": [],
                }
            ],
        )
        self.assertEqual(alias_ranked[0]["category_score"], 1.0)

    def test_negative_constraints_are_excluded_from_query_and_results(self) -> None:
        signals = {
            **self.ai.signals(),
            "summary": "绿色户外杯，避免一次性产品",
        }
        query_text = _signal_text(signals)
        self.assertIn("绿色", query_text)
        self.assertNotIn("一次性", query_text)

        common = {
            "category_name": "杯子",
            "structured": CandidateMatcherAI._profile(),
            "embedding": [1.0, 1.0, 1.0],
            "lifecycle_status": "shipped",
        }
        ranked = rank_entities(
            signals=signals,
            query_embedding=[1.0, 1.0, 1.0],
            entities=[
                {
                    **common,
                    "id": 1,
                    "entity_kind": "product",
                    "entity_id": "1",
                    "keycode": "P-EXCLUDED",
                    "search_text": "绿色 一次性 不锈钢 杯子",
                },
                {
                    **common,
                    "id": 2,
                    "entity_kind": "product",
                    "entity_id": "2",
                    "keycode": "P-KEPT",
                    "search_text": "绿色 可重复使用 不锈钢 杯子",
                },
            ],
        )
        self.assertEqual(
            [item["product"]["keycode"] for item in ranked],
            ["P-KEPT"],
        )

    def test_v1_product_rows_remain_readable_as_product_entities(self) -> None:
        case = create_case(
            self.matcher_db,
            original_name="legacy.pdf",
            stored_relpath="legacy.pdf",
            sha256="b" * 64,
            size_bytes=1,
            mimetype="application/pdf",
            vision_model="legacy",
            embedding_model="legacy",
        )
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            connection.execute(
                """
                INSERT INTO trend_matches (
                    case_id, product_id, rank, score, semantic_score,
                    attribute_score, category_score, lexical_score,
                    reasons_json, differences_json, product_snapshot_json, created_at
                ) VALUES (?, 17, 1, .8, .8, .7, .6, .5, '[]', '[]', ?, ?)
                """,
                (str(case["id"]), '{"id":17,"keycode":"LEGACY"}', time.time()),
            )
            connection.commit()
        matches, total = list_matches(self.matcher_db, case_id=str(case["id"]))
        self.assertEqual(total, 1)
        self.assertEqual(matches[0]["result_schema_version"], 1)
        self.assertEqual(matches[0]["entity_kind"], "product")
        self.assertEqual(matches[0]["entity_id"], "17")
        self.assertEqual(matches[0]["product_id"], 17)
        self.assertEqual(matches[0]["product"]["keycode"], "LEGACY")

    def test_legacy_v2_candidate_kind_is_migrated_to_candidate_item(self) -> None:
        case = create_case(
            self.matcher_db,
            original_name="legacy-candidate.pdf",
            stored_relpath="legacy-candidate.pdf",
            sha256="e" * 64,
            size_bytes=1,
            mimetype="application/pdf",
            vision_model="legacy",
            embedding_model="legacy",
        )
        candidate_id = "00000000-0000-4000-8000-000000000001"
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            connection.execute("DROP INDEX idx_trend_entity_matches_rank")
            connection.execute("DROP TABLE trend_entity_matches")
            connection.execute(
                """
                CREATE TABLE trend_entity_matches (
                    case_id TEXT NOT NULL REFERENCES trend_cases(id) ON DELETE CASCADE,
                    entity_kind TEXT NOT NULL CHECK(entity_kind IN ('product', 'candidate')),
                    entity_id TEXT NOT NULL, rank INTEGER NOT NULL CHECK(rank > 0),
                    score REAL NOT NULL, semantic_score REAL NOT NULL DEFAULT 0,
                    attribute_score REAL NOT NULL DEFAULT 0,
                    category_score REAL NOT NULL DEFAULT 0,
                    lexical_score REAL NOT NULL DEFAULT 0,
                    reasons_json TEXT NOT NULL DEFAULT '[]',
                    differences_json TEXT NOT NULL DEFAULT '[]',
                    entity_snapshot_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
                    PRIMARY KEY(case_id, entity_kind, entity_id), UNIQUE(case_id, rank)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO trend_entity_matches VALUES (
                    ?, 'candidate', ?, 1, .8, .8, .7, .6, .5,
                    '[]', '[]', ?, ?
                )
                """,
                (str(case["id"]), candidate_id, '{"id":"' + candidate_id + '"}', time.time()),
            )
            connection.commit()

        ensure_matcher_store(self.product_db, self.matcher_db)
        matches, total = list_matches(self.matcher_db, case_id=str(case["id"]))
        self.assertEqual(total, 1)
        self.assertEqual(matches[0]["entity_kind"], "candidate_item")
        self.assertEqual(matches[0]["candidate_item"]["id"], candidate_id)
        with closing(sqlite3.connect(self.matcher_db)) as connection:
            stored_kind = connection.execute(
                "SELECT entity_kind FROM trend_entity_matches WHERE case_id = ?",
                (str(case["id"]),),
            ).fetchone()[0]
        self.assertEqual(stored_kind, "candidate_item")

    def test_machine_token_candidate_routes_are_read_only_and_asset_scoped(self) -> None:
        candidate, asset = self._candidate("route")
        other, other_asset = self._candidate("route-other", (10, 20, 30))
        product = self._product("P-ROUTE-SCOPE")
        product_image = self.assets / "product-route-scope.png"
        Image.new("RGB", (64, 64), (40, 80, 120)).save(product_image)
        product_asset = add_asset(
            self.product_db,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="product-route-scope.png",
            stored_relpath=product_image.name,
            mimetype="image/png",
            size_bytes=product_image.stat().st_size,
            sha256=hashlib.sha256(product_image.read_bytes()).hexdigest(),
        )
        while self.service.process_once():
            pass
        token = "m" * 40
        app = Flask(__name__)
        register_product_matcher_routes(
            app,
            ProductMatcherRouteDeps(
                service=self.service,
                worker=ProductMatcherWorker(self.service),
                token=token,
                allow_insecure_localhost=True,
                get_product=get_product,
                get_asset=get_asset,
                list_assets=list_assets,
                asset_path=lambda value: self.assets / str(value.get("stored_relpath") or ""),
            ),
        )
        client = app.test_client()
        headers = {"Authorization": f"Bearer {token}"}
        detail = client.get(
            f"/api/product-matcher/candidates/{candidate['id']}", headers=headers
        )
        thumbnail = client.get(
            f"/api/product-matcher/candidates/{candidate['id']}/assets/{asset['id']}/thumbnail",
            headers=headers,
        )
        crossed = client.get(
            f"/api/product-matcher/candidates/{candidate['id']}/assets/{other_asset['id']}/thumbnail",
            headers=headers,
        )
        write = client.post(
            f"/api/product-matcher/candidates/{candidate['id']}",
            headers=headers,
            json={"category_id": None},
        )
        denied = client.get(f"/api/product-matcher/candidates/{other['id']}")
        product_thumbnail = client.get(
            f"/api/product-matcher/assets/{product_asset['id']}/thumbnail",
            headers=headers,
        )

        self.assertEqual(detail.status_code, 200)
        public = detail.get_json()["candidate_item"]
        self.assertEqual(public["id"], str(candidate["id"]))
        self.assertTrue(public["tags"])
        self.assertTrue(public["sources"])
        self.assertNotIn("keycode", public)
        self.assertNotIn("name", public)
        self.assertNotIn("stage", public)
        self.assertEqual(thumbnail.status_code, 200)
        self.assertEqual(thumbnail.mimetype, "image/jpeg")
        for response in (detail, thumbnail, crossed):
            self.assertIn("private", response.headers.get("Cache-Control", ""))
            self.assertIn("no-store", response.headers.get("Cache-Control", ""))
            self.assertIn("Authorization", response.headers.get("Vary", ""))
            self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(crossed.status_code, 404)
        self.assertEqual(product_thumbnail.status_code, 200)
        self.assertEqual(write.status_code, 405)
        self.assertEqual(denied.status_code, 401)

        with closing(sqlite3.connect(self.product_db)) as connection:
            connection.execute(
                "UPDATE candidate_items SET status = 'archived' WHERE id = ?",
                (str(candidate["id"]),),
            )
            connection.execute(
                "UPDATE products SET is_active = 0 WHERE id = ?",
                (int(product["id"]),),
            )
            connection.commit()
        archived_detail = client.get(
            f"/api/product-matcher/candidates/{candidate['id']}", headers=headers
        )
        archived_thumbnail = client.get(
            f"/api/product-matcher/candidates/{candidate['id']}/assets/{asset['id']}/thumbnail",
            headers=headers,
        )
        inactive_product_thumbnail = client.get(
            f"/api/product-matcher/assets/{product_asset['id']}/thumbnail",
            headers=headers,
        )
        self.assertEqual(archived_detail.status_code, 404)
        self.assertEqual(archived_thumbnail.status_code, 404)
        self.assertEqual(inactive_product_thumbnail.status_code, 404)

    def test_candidate_prompt_never_includes_filename_as_visual_evidence(self) -> None:
        captured: dict[str, object] = {}
        ai = OpenAIProductMatcherAI.__new__(OpenAIProductMatcherAI)

        def fake_vision_json(*, prompt, image_paths):
            captured["prompt"] = prompt
            captured["paths"] = list(image_paths)
            return CandidateMatcherAI._profile()

        ai._vision_json = fake_vision_json
        path = Path("SECRET_GREEN_CUP_DO_NOT_TRUST_FILENAME.png")
        profile = ai.profile_candidate([path])

        self.assertEqual(profile["product_type"], "杯子")
        self.assertEqual(captured["paths"], [path])
        self.assertNotIn(path.name, str(captured["prompt"]))
        self.assertIn("不得把文件名", str(captured["prompt"]))


if __name__ == "__main__":
    unittest.main()
