from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from flask import Flask
from PIL import Image

from portal_tools.product_library.routes import product_library_product_editor, thumbnail_product_library_asset
from portal_tools.product_library.thumbnails import product_library_thumbnail_path
from portal_tools.product_library.view_model import ProductLibraryViewModelDeps, build_product_library_view_model


class ProductLibraryPerformanceTests(unittest.TestCase):
    def test_view_model_paginates_at_48_and_clamps_page(self) -> None:
        app = Flask(__name__)
        for rule, endpoint in [
            ("/product-library", "product_library_home"),
            ("/template", "download_product_library_template"),
            ("/export", "export_product_library_data"),
            ("/products", "create_product_library_product_route"),
            ("/public-fields", "update_product_library_public_fields_route"),
            ("/import", "import_product_library_products"),
            ("/inbox", "upload_product_library_inbox"),
            ("/products/<int:product_id>/qr", "download_product_library_qr_pdf"),
            ("/products/<int:product_id>/editor", "product_library_product_editor"),
        ]:
            app.add_url_rule(rule, endpoint=endpoint)
        products = [
            {
                "id": index + 1,
                "keycode": f"PAGE-{index + 1:03d}",
                "lifecycle_status": "shipped",
                "public_token": "",
                "public_fields": [],
            }
            for index in range(55)
        ]

        def list_page(_db, **kwargs):
            rows = products
            limit = kwargs.get("limit", 1000)
            if limit is None:
                return list(rows)
            offset = int(kwargs.get("offset", 0))
            return list(rows[offset : offset + int(limit)])

        deps = ProductLibraryViewModelDeps(
            ensure_db=lambda: Path("unused.db"),
            list_products=list_page,
            assets_by_product=lambda: {},
            product_stats=lambda _db: {"active_total": 55, "sampling_total": 0, "shipped_total": 55},
            can_edit=lambda: False,
            list_import_batches=lambda _db, limit: [],
            public_pdf_url=lambda _product: "",
            max_upload_mb=100,
        )
        with app.test_request_context("/product-library?category=shipped&page=2"):
            view = build_product_library_view_model(deps)

        self.assertEqual(view["page"], 2)
        self.assertEqual(view["page_count"], 2)
        self.assertEqual(view["page_start"], 49)
        self.assertEqual(view["page_end"], 55)
        self.assertEqual(len(view["products"]), 7)
        self.assertEqual(view["products"][0]["keycode"], "PAGE-049")

    def test_webp_thumbnail_is_bounded_cached_and_source_is_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "large.png"
            Image.new("RGB", (1800, 1200), (16, 120, 160)).save(source)
            source_bytes = source.read_bytes()

            gallery = product_library_thumbnail_path(source, 9, "gallery")
            cached = product_library_thumbnail_path(source, 9, "gallery")
            table = product_library_thumbnail_path(source, 9, "table")

            self.assertEqual(gallery, cached)
            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertLess(gallery.stat().st_size, source.stat().st_size)
            with Image.open(gallery) as image:
                self.assertEqual(image.format, "WEBP")
                self.assertLessEqual(max(image.size), 640)
            with Image.open(table) as image:
                self.assertLessEqual(max(image.size), 160)

    def test_thumbnail_route_sets_private_seven_day_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source_dir = Path(temp_dir) / "read-only-source"
            source_dir.mkdir()
            source = source_dir / "source.jpg"
            Image.new("RGB", (1000, 600), (220, 120, 30)).save(source, quality=95)
            deps = SimpleNamespace(
                ensure_db=lambda: Path(temp_dir) / "unused.db",
                get_asset=lambda _db, asset_id: {"id": asset_id, "asset_type": "image"},
                asset_path=lambda _asset: source,
            )
            app = Flask(__name__)
            with app.test_request_context("/thumbnail"):
                response = thumbnail_product_library_asset(deps, 3, "table")
                response.direct_passthrough = False
                payload = response.get_data()
                response.close()

            self.assertEqual(response.mimetype, "image/webp")
            self.assertEqual(response.headers.get("Cache-Control"), "private, max-age=604800")
            self.assertGreater(len(payload), 0)
            self.assertTrue(any((Path(temp_dir) / "thumbnails").glob("3-table-*.webp")))
            self.assertFalse((source_dir / ".thumbnails").exists())

    def test_editor_partial_is_loaded_separately_from_main_template(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        app = Flask(__name__, template_folder=str(project_root / "templates"))
        app.add_url_rule("/products/<int:product_id>", endpoint="update_product_library_product_route")
        app.add_url_rule("/products/<int:product_id>/delete", endpoint="delete_product_library_product_route")
        product = {
            "id": 12,
            "keycode": "LAZY-EDITOR-001",
            "barcode": "",
            "name_zh": "按需编辑",
            "name_en": "Lazy Editor",
            "material": "PP",
            "price": "1.00",
            "lifecycle_status": "sampling",
            "public_fields": ["keycode", "name_zh"],
            "is_active": True,
        }
        deps = SimpleNamespace(
            require_editor=lambda: None,
            csrf_token=lambda: "product-library-test-csrf",
            ensure_db=lambda: Path("unused.db"),
            get_product=lambda _db, _product_id: product,
        )

        with app.test_request_context("/editor?view=gallery&page=2"):
            html = product_library_product_editor(deps, 12)

        main_template = (project_root / "templates" / "product_library.html").read_text(encoding="utf-8")
        self.assertIn('class="product-edit-form"', html)
        self.assertEqual(html.count('name="csrf_token" value="product-library-test-csrf"'), 2)
        self.assertIn("LAZY-EDITOR-001", html)
        self.assertNotIn('class="product-edit-form"', main_template)
        self.assertIn("data-editor-url", main_template)


if __name__ == "__main__":
    unittest.main()
