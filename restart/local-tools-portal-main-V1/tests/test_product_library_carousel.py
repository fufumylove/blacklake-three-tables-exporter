from __future__ import annotations

import unittest
from pathlib import Path

from flask import Flask

from portal_tools.product_library.view_model import product_library_product_view


class ProductLibraryCarouselTests(unittest.TestCase):
    def test_product_view_exposes_all_images_in_sort_order(self) -> None:
        app = Flask(__name__)
        app.add_url_rule("/assets/<int:asset_id>", endpoint="download_product_library_asset")
        app.add_url_rule("/assets/<int:asset_id>/delete", endpoint="delete_product_library_asset_route")
        app.add_url_rule("/assets/<int:asset_id>/preview", endpoint="preview_product_library_asset")
        app.add_url_rule("/assets/<int:asset_id>/thumbnail/<variant>", endpoint="thumbnail_product_library_asset")
        app.add_url_rule("/products/<int:product_id>/qr", endpoint="download_product_library_qr_pdf")
        app.add_url_rule("/products/<int:product_id>/editor", endpoint="product_library_product_editor")
        app.add_url_rule("/public/<token>.pdf", endpoint="public_product_library_pdf")
        product = {
            "id": 7,
            "keycode": "FOUR-IMAGE-001",
            "lifecycle_status": "shipped",
            "public_token": "public-token",
            "public_fields": ["keycode", "image"],
        }
        assets = [
            {"id": 11, "asset_type": "image", "original_name": "one.jpg"},
            {"id": 12, "asset_type": "image", "original_name": "two.jpg"},
            {"id": 13, "asset_type": "image", "original_name": "three.jpg"},
            {"id": 14, "asset_type": "image", "original_name": "four.jpg"},
            {"id": 15, "asset_type": "stp", "original_name": "model.stp"},
        ]

        with app.test_request_context():
            view = product_library_product_view(product, assets, public_pdf_url=lambda _product: "https://example.test/public.pdf")

        self.assertEqual([item["id"] for item in view["image_assets"]], [11, 12, 13, 14])
        self.assertEqual(view["first_image"]["id"], 11)
        self.assertEqual(view["image_assets"][3]["preview_route"], "/assets/14/preview")
        self.assertEqual(view["image_assets"][3]["thumbnail_gallery_route"], "/assets/14/thumbnail/gallery")
        self.assertEqual(len(view["assets"]), 5)

    def test_template_and_script_lazy_load_later_slides(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        template = (project_root / "templates" / "product_library.html").read_text(encoding="utf-8")
        script = (project_root / "static" / "product_library.js").read_text(encoding="utf-8")

        self.assertIn("data-product-image-carousel", template)
        self.assertIn("data-product-image-previous", template)
        self.assertIn("data-product-image-next", template)
        self.assertIn('data-src="{{ image.thumbnail_gallery_route }}"', template)
        self.assertIn('href="{{ image.preview_route }}"', template)
        self.assertIn('image.setAttribute("src", (globalThis.PortalMount?.url || (value => value))(image.dataset.src))', script)
        self.assertIn('event.key === "ArrowLeft"', script)
        self.assertIn('event.key === "ArrowRight"', script)

    def test_gallery_keycode_has_a_dedicated_wrapping_row(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        template = (project_root / "templates" / "product_library.html").read_text(encoding="utf-8")
        styles = (project_root / "static" / "styles.css").read_text(encoding="utf-8")

        self.assertIn('class="product-gallery-keycode"', template)
        self.assertIn("<strong>{{ product.keycode }}</strong>", template)
        self.assertIn("v='20260902-product-keycode-tool-sidebar-1'", template)
        self.assertIn(".product-gallery-keycode > strong", styles)
        keycode_rule = styles.split(".product-gallery-keycode > strong", 1)[1].split("}", 1)[0]
        self.assertIn("overflow-wrap: anywhere", keycode_rule)
        self.assertIn("white-space: normal", keycode_rule)
        self.assertNotIn("text-overflow: ellipsis", keycode_rule)


if __name__ == "__main__":
    unittest.main()
