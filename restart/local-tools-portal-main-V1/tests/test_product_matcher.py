from __future__ import annotations

import io
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from flask import Flask
from PIL import Image
from reportlab.pdfgen import canvas

from portal_tools.product_matcher.documents import (
    TREND_IMAGE_MAX_DECODE_PIXELS,
    TrendDocumentError,
    prepare_trend_document,
)
from portal_tools.product_matcher.routes import ProductMatcherRouteDeps, register_product_matcher_routes
from portal_tools.product_matcher.service import (
    ProductMatcherService,
    ProductMatcherServiceError,
    ProductMatcherWorker,
    rank_products,
)
from portal_tools.product_matcher.store import (
    confirm_case,
    ensure_matcher_store,
    get_case,
    list_category_suggestions,
    list_matches,
    search_product_fts,
)
from product_library_store import (
    add_asset,
    create_category,
    get_asset,
    get_product,
    list_assets,
    list_products,
    product_stats,
    upsert_product,
)


class FakeMatcherAI:
    vision_model = "fake-vision-v1"
    embedding_model = "fake-embedding-v1"

    def profile_candidate(self, image_paths):
        return {
            "image_description": "绿色圆柱形饮水容器",
            "product_type": "杯子",
            "category_suggestion": "杯子",
            "category_confidence": 0.9,
            "category_evidence": ["可见圆柱形杯身"],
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
        name = f"{product.get('name_zh', '')} {product.get('name_en', '')}".lower()
        is_cup = "杯" in name or "cup" in name
        return {
            "image_description": "圆柱形饮水容器" if is_cup else "方形午餐容器",
            "product_type": "杯子" if is_cup else "饭盒",
            "category_suggestion": "杯子" if is_cup else "饭盒",
            "category_confidence": 0.95,
            "category_evidence": ["产品名称和外形"],
            "materials": [str(product.get("material") or "")],
            "colors": ["绿色"] if is_cup else ["蓝色"],
            "shapes": ["圆柱形"] if is_cup else ["方形"],
            "patterns": [],
            "styles": ["户外"],
            "features": ["便携"],
            "use_scenarios": ["户外"],
            "audiences": ["成人"],
            "keywords_zh": ["水杯" if is_cup else "饭盒"],
            "keywords_en": ["cup" if is_cup else "lunch box"],
        }

    def analyze_trend(self, *, page_paths, page_texts):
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
            "evidence": [{"page": 1, "region": "整页", "signal": "绿色户外杯"}],
            "confidence": 0.9,
            "uncertainties": [],
            "summary": "绿色户外不锈钢杯",
        }

    def embed_text(self, text):
        normalized = str(text).lower()
        return [
            float("杯" in normalized or "cup" in normalized),
            float("饭盒" in normalized or "lunch box" in normalized),
            1.0,
        ]


def _make_pdf(path: Path, pages: int, text: str = "trend data") -> None:
    pdf = canvas.Canvas(str(path))
    for page in range(pages):
        pdf.drawString(72, 720, f"{text} page {page + 1}")
        pdf.showPage()
    pdf.save()


class ProductMatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.product_db = self.root / "product-library.db"
        self.matcher_db = self.root / "matcher.db"
        self.assets = self.root / "assets"
        self.state = self.root / "matcher-state"
        self.assets.mkdir()
        ensure_matcher_store(self.product_db, self.matcher_db)
        self.ai = FakeMatcherAI()
        self.service = ProductMatcherService(
            product_db_path=self.product_db,
            matcher_db_path=self.matcher_db,
            product_asset_dir=self.assets,
            matcher_state_dir=self.state,
            ai=self.ai,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _add_product(self, keycode: str, name: str, lifecycle: str):
        product, _ = upsert_product(
            self.product_db,
            keycode=keycode,
            name_zh=name,
            material="不锈钢",
            lifecycle_status=lifecycle,
        )
        return product

    def _drain_indexes(self) -> None:
        while self.service.process_once():
            pass

    def test_category_suggestion_read_is_empty_before_matcher_schema_exists(self) -> None:
        product_db = self.root / "product-library-core-only.db"

        self.assertEqual(list_category_suggestions(product_db), [])

    def test_index_is_incremental_and_preserves_product_fields(self) -> None:
        category = create_category(self.product_db, name="杯子", aliases="水杯, cup")
        product, _ = upsert_product(
            self.product_db,
            keycode="CUP-001",
            name_zh="绿色户外杯",
            material="不锈钢",
            lifecycle_status="sampling",
            category_id=category["id"],
            category_source="manual",
        )
        image_path = self.assets / "cup.png"
        Image.new("RGB", (120, 180), (30, 160, 90)).save(image_path)
        add_asset(
            self.product_db,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="cup.png",
            stored_relpath="cup.png",
        )

        self._drain_indexes()
        refreshed = get_product(self.product_db, int(product["id"]))
        stats = product_stats(self.product_db)

        self.assertEqual(refreshed["name_zh"], "绿色户外杯")
        self.assertEqual(refreshed["category_source"], "manual")
        self.assertEqual(stats["index_ready_total"], 1)
        self.assertEqual(stats["index_failed_total"], 0)

    def test_lifecycle_is_not_part_of_match_sorting(self) -> None:
        products = [
            {
                "id": 1,
                "keycode": "CANDIDATE",
                "lifecycle_status": "candidate",
                "category_name": "杯子",
                "structured": {"colors": ["绿色"], "materials": ["不锈钢"]},
                "embedding": [1, 0, 1],
                "search_text": "绿色 不锈钢 杯子",
            },
            {
                "id": 2,
                "keycode": "SHIPPED",
                "lifecycle_status": "shipped",
                "category_name": "杯子",
                "structured": {"colors": ["蓝色"], "materials": ["塑料"]},
                "embedding": [0, 1, 1],
                "search_text": "蓝色 塑料 杯子",
            },
        ]
        signals = self.ai.analyze_trend(page_paths=[Path("page.png")], page_texts=[""])
        ranked = rank_products(signals=signals, query_embedding=[1, 0, 1], products=products)

        self.assertEqual([item["product"]["keycode"] for item in ranked], ["CANDIDATE", "SHIPPED"])
        self.assertNotIn("lifecycle", " ".join(ranked[0]["reasons"]).lower())

    def test_product_snapshot_link_uses_product_library_query_parameter(self) -> None:
        product = {
            "id": 1,
            "keycode": "CUP-LINK-001",
            "lifecycle_status": "candidate",
            "category_name": "杯子",
            "structured": {},
            "embedding": [1, 0, 1],
            "search_text": "杯子",
        }
        signals = self.ai.analyze_trend(page_paths=[Path("page.png")], page_texts=[""])

        ranked = rank_products(
            signals=signals,
            query_embedding=[1, 0, 1],
            products=[product],
        )

        self.assertEqual(
            ranked[0]["product"]["product_url"],
            "/product-library?q=CUP-LINK-001",
        )
        self.assertNotIn("?query=", ranked[0]["product"]["product_url"])

    def test_fts5_is_used_as_the_lexical_retrieval_layer(self) -> None:
        self._add_product("CUP-FTS", "绿色户外杯", "sampling")
        self._add_product("BOX-FTS", "蓝色午餐饭盒", "sampling")
        self._drain_indexes()

        hits = search_product_fts(self.product_db, ["杯子"])
        products = {item["keycode"]: item for item in list_products(self.product_db)}

        self.assertIn(int(products["CUP-FTS"]["id"]), hits)
        self.assertNotIn(int(products["BOX-FTS"]["id"]), hits)
        self.assertGreater(hits[int(products["CUP-FTS"]["id"])], 0)

    def test_confirmation_is_required_before_matching(self) -> None:
        self._add_product("CUP-001", "绿色户外杯", "sampling")
        self._drain_indexes()
        source = io.BytesIO()
        Image.new("RGB", (40, 40), (30, 160, 90)).save(source, format="PNG")
        source.seek(0)
        case = self.service.create_case_from_upload(
            filename="trend.png",
            stream=source,
            mimetype="image/png",
        )

        self.assertTrue(self.service.process_once())
        analyzed = get_case(self.matcher_db, case["id"])
        before, total_before = list_matches(self.matcher_db, case_id=case["id"])
        self.assertEqual(analyzed["status"], "awaiting_confirmation")
        self.assertEqual((before, total_before), ([], 0))

        confirm_case(self.matcher_db, case_id=case["id"], signals=analyzed["signals"])
        self.assertTrue(self.service.process_once())
        completed = get_case(self.matcher_db, case["id"])
        matches, total = list_matches(self.matcher_db, case_id=case["id"])
        self.assertEqual(completed["status"], "ready")
        self.assertTrue(str(completed["index_version"]).startswith("entity-v2:p1:c0:"))
        self.assertEqual(total, 1)
        self.assertEqual(matches[0]["product"]["lifecycle_status"], "sampling")

    def test_legacy_candidate_lifecycle_is_not_indexed_or_matched(self) -> None:
        legacy = self._add_product("LEGACY-CANDIDATE", "绿色户外杯", "sampling")
        with sqlite3.connect(self.product_db) as connection:
            connection.execute(
                "UPDATE products SET lifecycle_status = 'candidate' WHERE id = ?",
                (int(legacy["id"]),),
            )
        self._add_product("SHIPPED-ONLY", "绿色户外杯", "shipped")
        self._drain_indexes()
        with sqlite3.connect(self.product_db) as connection:
            legacy_status = connection.execute(
                "SELECT index_status FROM product_search_profiles WHERE product_id = ?",
                (int(legacy["id"]),),
            ).fetchone()[0]
        self.assertEqual(legacy_status, "pending")

        source = io.BytesIO()
        Image.new("RGB", (40, 40), (30, 160, 90)).save(source, format="PNG")
        source.seek(0)
        case = self.service.create_case_from_upload(
            filename="trend.png",
            stream=source,
            mimetype="image/png",
        )
        self.assertTrue(self.service.process_once())
        analyzed = get_case(self.matcher_db, case["id"])
        confirm_case(self.matcher_db, case_id=case["id"], signals=analyzed["signals"])
        self.assertTrue(self.service.process_once())

        matches, total = list_matches(self.matcher_db, case_id=case["id"])
        self.assertEqual(total, 1)
        self.assertEqual(matches[0]["product"]["keycode"], "SHIPPED-ONLY")

    def test_matching_waits_until_pending_product_indexes_are_processed(self) -> None:
        self._add_product("CUP-WAIT", "绿色户外杯", "sampling")
        source = io.BytesIO()
        Image.new("RGB", (40, 40), (30, 160, 90)).save(source, format="PNG")
        source.seek(0)
        case = self.service.create_case_from_upload(
            filename="trend.png",
            stream=source,
            mimetype="image/png",
        )

        self.assertTrue(self.service.process_once())
        analyzed = get_case(self.matcher_db, case["id"])
        confirm_case(self.matcher_db, case_id=case["id"], signals=analyzed["signals"])

        self.assertTrue(self.service.process_once())
        waiting = get_case(self.matcher_db, case["id"])
        self.assertEqual(waiting["status"], "queued_matching")
        self.assertEqual(product_stats(self.product_db)["index_ready_total"], 1)

        self.assertTrue(self.service.process_once())
        self.assertEqual(get_case(self.matcher_db, case["id"])["status"], "ready")

    def test_document_limits_and_corruption_fail_closed(self) -> None:
        source = self.root / "three-pages.pdf"
        _make_pdf(source, 3)
        with self.assertRaisesRegex(TrendDocumentError, "超过 2 页"):
            prepare_trend_document(source, self.root / "prepared", max_pages=2)

        broken = self.root / "broken.pdf"
        broken.write_bytes(b"not-a-pdf")
        with self.assertRaisesRegex(TrendDocumentError, "损坏|无法读取"):
            prepare_trend_document(broken, self.root / "broken-prepared")

    def test_pdf_page_render_pixel_limit_fails_closed(self) -> None:
        source = self.root / "oversized-page.pdf"
        pdf = canvas.Canvas(str(source), pagesize=(100_000, 100_000))
        pdf.drawString(72, 72, "oversized")
        pdf.showPage()
        pdf.save()

        with self.assertRaisesRegex(TrendDocumentError, "尺寸过大"):
            prepare_trend_document(source, self.root / "oversized-prepared")

        self.assertGreater(TREND_IMAGE_MAX_DECODE_PIXELS, 0)

    def test_machine_routes_require_token_and_expose_no_product_write(self) -> None:
        worker = ProductMatcherWorker(self.service)
        token = "t" * 40
        app = Flask(__name__)
        register_product_matcher_routes(
            app,
            ProductMatcherRouteDeps(
                service=self.service,
                worker=worker,
                token=token,
                allow_insecure_localhost=True,
                get_product=get_product,
                get_asset=get_asset,
                list_assets=list_assets,
                asset_path=lambda asset: self.assets / str(asset.get("stored_relpath") or ""),
            ),
        )
        client = app.test_client()
        denied = client.get("/api/product-matcher/status")
        allowed = client.get(
            "/api/product-matcher/status",
            headers={"Authorization": f"Bearer {token}"},
        )
        product_write = client.post(
            "/api/product-matcher/products/1",
            headers={"Authorization": f"Bearer {token}"},
            json={"name_zh": "should not write"},
        )

        self.assertEqual(denied.status_code, 401)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(product_write.status_code, 405)

    def test_machine_routes_reject_non_loopback_plain_http(self) -> None:
        worker = ProductMatcherWorker(self.service)
        token = "t" * 40
        app = Flask(__name__)
        register_product_matcher_routes(
            app,
            ProductMatcherRouteDeps(
                service=self.service,
                worker=worker,
                token=token,
                allow_insecure_localhost=True,
                get_product=get_product,
                get_asset=get_asset,
                list_assets=list_assets,
                asset_path=lambda asset: self.assets / str(asset.get("stored_relpath") or ""),
            ),
        )
        response = app.test_client().get(
            "/api/product-matcher/status",
            headers={"Authorization": f"Bearer {token}"},
            environ_base={"REMOTE_ADDR": "203.0.113.7"},
        )
        self.assertEqual(response.status_code, 403)

    def test_upload_filename_cannot_escape_case_directory(self) -> None:
        source = io.BytesIO()
        Image.new("RGB", (20, 20), (255, 255, 255)).save(source, format="PNG")
        source.seek(0)
        case = self.service.create_case_from_upload(
            filename="../../outside.png",
            stream=source,
            mimetype="image/png",
        )
        stored = (self.state / str(case["stored_relpath"])).resolve()
        stored.relative_to(self.state.resolve())
        self.assertEqual(stored.name, "original.png")
        self.assertFalse((self.root / "outside.png").exists())

    def test_missing_visual_configuration_fails_explicitly(self) -> None:
        service = ProductMatcherService(
            product_db_path=self.product_db,
            matcher_db_path=self.matcher_db,
            product_asset_dir=self.assets,
            matcher_state_dir=self.state,
            ai=None,
            configuration_error="视觉模型未配置",
        )
        with self.assertRaisesRegex(ProductMatcherServiceError, "视觉模型未配置"):
            service.create_case_from_upload(
                filename="trend.png",
                stream=io.BytesIO(b"not-used"),
                mimetype="image/png",
            )
        self.assertFalse(service.status()["configured"])
        self.assertEqual(service.status()["configuration_error"], "视觉模型未配置")

    def test_ten_thousand_product_ranking_is_bounded(self) -> None:
        products = [
            {
                "id": index,
                "keycode": f"P-{index:05d}",
                "name_zh": "绿色户外杯" if index % 2 else "蓝色午餐饭盒",
                "lifecycle_status": ("candidate", "sampling", "shipped")[index % 3],
                "category_name": "杯子" if index % 2 else "饭盒",
                "structured": {
                    "colors": ["绿色"] if index % 2 else ["蓝色"],
                    "materials": ["不锈钢"],
                    "shapes": ["圆柱形"] if index % 2 else ["方形"],
                    "styles": ["户外"],
                    "features": ["便携"],
                    "use_scenarios": ["户外"],
                    "audiences": ["成人"],
                },
                "embedding": [1, 0, 1] if index % 2 else [0, 1, 1],
                "search_text": "绿色 不锈钢 杯子 户外 便携" if index % 2 else "蓝色 不锈钢 饭盒",
            }
            for index in range(1, 10_001)
        ]
        signals = self.ai.analyze_trend(page_paths=[Path("page.png")], page_texts=[""])
        started = time.perf_counter()
        ranked = rank_products(
            signals=signals,
            query_embedding=[1, 0, 1],
            products=products,
            max_results=200,
        )
        elapsed = time.perf_counter() - started

        self.assertEqual(len(ranked), 200)
        self.assertTrue(all(item["product"]["category_name"] == "杯子" for item in ranked))
        self.assertLess(elapsed, 8.0)


if __name__ == "__main__":
    unittest.main()
