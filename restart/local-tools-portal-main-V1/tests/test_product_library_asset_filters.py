import tempfile
import unittest
from pathlib import Path
from flask import Flask
from product_library_store import upsert_product, add_asset, list_products
from portal_tools.product_library.view_model import product_library_asset_filters


class AssetFilterTests(unittest.TestCase):
    def test_combinations_counts_and_pagination(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'products.db'
            for code, assets in [('STEP', [('stp', 'part.STEP'), ('image', 'part.jpg')]), ('OBJ', [('model3d', 'part.obj')]), ('EMPTY', [])]:
                product, _ = upsert_product(db, keycode=code)
                for kind, name in assets:
                    add_asset(db, product_id=product['id'], asset_type=kind, original_name=name, stored_relpath=name)
            def codes(filters, **kwargs):
                return {row['keycode'] for row in list_products(db, asset_filters=filters, **kwargs)}
            self.assertEqual(codes(['has_model']), {'STEP', 'OBJ'})
            self.assertEqual(codes(['has_stp']), {'STEP'})
            self.assertEqual(codes(['no_model']), {'EMPTY'})
            self.assertEqual(codes(['has_model', 'no_image']), {'OBJ'})
            self.assertEqual(codes(['has_model', 'no_model', 'no_image']), {'OBJ', 'EMPTY'})
            self.assertEqual(codes(['has_model', 'has_image']), {'STEP'})
            self.assertEqual(codes(['has_stp', 'no_stp']), {'STEP', 'OBJ', 'EMPTY'})
            self.assertEqual(codes(['has_model'], query='STEP', limit=1), {'STEP'})
            self.assertEqual(codes(['has_model'], limit=1, offset=1), {'STEP'})
            self.assertEqual(list_products(db, asset_filters=['has_stp'])[0]['asset_count'], 2)

    def test_repeated_query_values(self):
        app = Flask(__name__)
        with app.test_request_context('/?asset_filter=has_model&asset_filter=no_image&asset_filter=bad&asset_filter=has_model'):
            self.assertEqual(product_library_asset_filters(), ['has_model', 'no_image'])

    def test_view_pagination_and_export_preserve_multiple_filters(self):
        from types import SimpleNamespace
        from urllib.parse import parse_qs, urlparse
        from portal_tools.product_library.view_model import ProductLibraryViewModelDeps, build_product_library_view_model
        from portal_tools.product_library.routes import export_product_library_data
        app = Flask(__name__)
        for endpoint in ['product_library_home', 'download_product_library_template', 'export_product_library_data', 'create_product_library_product_route', 'update_product_library_public_fields_route', 'import_product_library_products', 'upload_product_library_inbox', 'download_product_library_qr_pdf', 'product_library_product_editor']:
            app.add_url_rule('/' + endpoint, endpoint=endpoint)
        calls = []
        rows = [dict(id=i, keycode=str(i), lifecycle_status='sampling', public_fields=[]) for i in range(55)]
        def listing(_db, **kwargs):
            calls.append(kwargs)
            self.assertEqual(kwargs['asset_filters'], ['has_model', 'no_image'])
            start = kwargs.get('offset', 0)
            return rows[start:start + kwargs['limit']] if kwargs.get('limit') else rows
        deps = ProductLibraryViewModelDeps(ensure_db=lambda: Path('unused'), list_products=listing, assets_by_product=lambda: {}, product_stats=lambda _: {}, can_edit=lambda: False, list_import_batches=lambda *a, **k: [], public_pdf_url=lambda _: '', max_upload_mb=100)
        with app.test_request_context('/?asset_filter=has_model&asset_filter=no_image'):
            view = build_product_library_view_model(deps)
            self.assertEqual(view['filtered_total'], 55)
            self.assertEqual(len(view['products']), 48)
            for key in ['next_page_route', 'export_route']:
                self.assertEqual(parse_qs(urlparse(view[key]).query)['asset_filter'], ['has_model', 'no_image'])
            output = []
            export_deps = SimpleNamespace(public_field_labels={}, public_field_keys=lambda _: [], ensure_db=deps.ensure_db, list_products=listing, assets_by_product=lambda: {}, public_pdf_url=lambda _: '', xlsx_bytes=lambda headers, data: output.extend(data) or b'xlsx', send_archived_bytes=lambda data, **kwargs: data)
            self.assertEqual(export_product_library_data(export_deps), b'xlsx')
            self.assertEqual(len(output), 55)
