from __future__ import annotations

import hashlib
import random
import re
import struct
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flask import Flask
from openpyxl import Workbook

from portal_tools.product_library import importer
from portal_tools.product_library.importer import (
    ProductLibraryImportDeps,
    import_product_library_from_workbook,
    product_library_zip_members,
)
from portal_tools.product_library.routes import (
    _csrf_gate,
    product_library_home,
    register_product_library_routes,
)


class ProductLibraryCsrfTests(unittest.TestCase):
    WRITE_PATHS = (
        "/product-library/products",
        "/product-library/products/1",
        "/product-library/public-fields",
        "/product-library/products/1/delete",
        "/product-library/assets/1/delete",
        "/product-library/import",
        "/product-library/inbox",
        "/product-library/categories",
        "/product-library/categories/1",
        "/product-library/categories/1/merge",
        "/product-library/search-index/rebuild",
        "/product-library/category-suggestions/1/accept",
        "/product-library/category-suggestions/1/reject",
    )

    def _app(self) -> Flask:
        app = Flask(__name__)
        app.secret_key = "product-library-csrf-test"
        deps = SimpleNamespace(
            require_editor=lambda: None,
            csrf_validator=lambda value: value == "bound-session-token",
        )
        register_product_library_routes(app, deps)
        return app

    def test_all_thirteen_formal_write_routes_fail_closed_without_valid_csrf(self) -> None:
        app = self._app()
        client = app.test_client()

        self.assertEqual(len(self.WRITE_PATHS), 13)
        for path in self.WRITE_PATHS:
            with self.subTest(path=path, token="missing"):
                self.assertEqual(client.post(path, data={}).status_code, 403)
            with self.subTest(path=path, token="forged"):
                self.assertEqual(
                    client.post(path, data={"csrf_token": "forged"}).status_code,
                    403,
                )

    def test_csrf_gate_accepts_only_the_bound_token_and_fails_on_validator_error(self) -> None:
        app = Flask(__name__)
        with app.test_request_context(
            "/product-library/products",
            method="POST",
            data={"csrf_token": "bound-session-token"},
        ):
            _csrf_gate(
                SimpleNamespace(
                    csrf_validator=lambda value: value == "bound-session-token"
                )
            )

        with app.test_request_context(
            "/product-library/products",
            method="POST",
            data={"csrf_token": "bound-session-token"},
        ):
            with self.assertRaisesRegex(Exception, "403 Forbidden"):
                _csrf_gate(
                    SimpleNamespace(
                        csrf_validator=mock.Mock(side_effect=RuntimeError("validator down"))
                    )
                )

    def test_home_context_and_every_formal_post_form_receive_csrf_token(self) -> None:
        app = Flask(__name__)
        app.add_url_rule("/", endpoint="index", view_func=lambda: "ok")
        deps = SimpleNamespace(
            tool_map={
                "product_library": {
                    "name": "产品资料库",
                    "run_endpoint": "index",
                }
            },
            script_directory=lambda: object(),
            base_template_context=lambda _directory: {},
            catalog_entry_by_key=lambda *_args, **_kwargs: {},
            official_catalog_key=lambda value: value,
            tool_route=lambda _tool: "/product-library",
            tool_usage_guide=lambda _tool: {},
            view_model=lambda: {"can_edit": True},
            csrf_token=lambda: "bound-session-token",
        )
        with app.test_request_context("/product-library"):
            with mock.patch(
                "portal_tools.product_library.routes.render_template",
                side_effect=lambda _name, **context: context,
            ):
                context = product_library_home(deps)
        self.assertEqual(
            context["product_library"]["csrf_token"], "bound-session-token"
        )

        project_root = Path(__file__).resolve().parents[1]
        template_expectations = {
            project_root / "templates" / "product_library.html": 10,
            project_root / "templates" / "product_library" / "_editor.html": 2,
        }
        for template_path, expected_count in template_expectations.items():
            text = template_path.read_text(encoding="utf-8")
            post_forms = re.findall(
                r'<form\b(?=[^>]*\bmethod="post")[^>]*>.*?</form>',
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            self.assertEqual(len(post_forms), expected_count, template_path.name)
            self.assertTrue(
                all('name="csrf_token"' in form for form in post_forms),
                template_path.name,
            )


class ProductLibraryZipSafetyTests(unittest.TestCase):
    def _zip(
        self,
        root: Path,
        members: list[tuple[str, bytes]],
        *,
        compression: int = zipfile.ZIP_DEFLATED,
    ) -> Path:
        path = root / "assets.zip"
        options = {"mode": "w", "compression": compression}
        if compression == zipfile.ZIP_DEFLATED:
            options["compresslevel"] = 9
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(path, **options) as archive:
                for name, payload in members:
                    archive.writestr(name, payload)
        return path

    def _workbook(self, root: Path, rows: list[list[object]]) -> Path:
        workbook_path = root / "products.xlsx"
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["keycode", "产品阶段", "图片文件名"])
        for row in rows:
            worksheet.append(row)
        workbook.save(workbook_path)
        workbook.close()
        return workbook_path

    def test_zip_rejects_normalized_basename_collisions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-names-") as name:
            root = Path(name)
            collision_sets = (
                [("same.jpg", b"a"), ("same.jpg", b"b")],
                [("first/photo.jpg", b"a"), ("second/PHOTO.JPG", b"b")],
                [("first/café.jpg", b"a"), ("second/cafe\u0301.JPG", b"b")],
            )
            for members in collision_sets:
                with self.subTest(names=[item[0] for item in members]):
                    zip_path = self._zip(root, members)
                    with self.assertRaisesRegex(
                        importer.ProductLibraryZipArchiveError,
                        "归一化同名成员",
                    ):
                        product_library_zip_members(zip_path)

    def test_preflight_rejects_limits_and_lied_count_before_zipfile(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-preflight-") as name:
            root = Path(name)

            archive_path = self._zip(root, [("one.jpg", b"1")])
            with mock.patch.object(
                importer,
                "MAX_PRODUCT_LIBRARY_ZIP_ARCHIVE_BYTES",
                archive_path.stat().st_size - 1,
            ), mock.patch.object(importer.zipfile, "ZipFile") as constructor:
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipArchiveError,
                    "文件大小",
                ):
                    product_library_zip_members(archive_path)
                constructor.assert_not_called()

            central_path = self._zip(root, [("one.jpg", b"1")])
            with mock.patch.object(
                importer,
                "MAX_PRODUCT_LIBRARY_ZIP_CENTRAL_DIRECTORY_BYTES",
                0,
            ), mock.patch.object(importer.zipfile, "ZipFile") as constructor:
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipArchiveError,
                    "中央目录",
                ):
                    product_library_zip_members(central_path)
                constructor.assert_not_called()

            lied_count_path = self._zip(
                root,
                [("one.jpg", b"1"), ("two.jpg", b"2")],
            )
            lied_count_bytes = bytearray(lied_count_path.read_bytes())
            eocd_offset = lied_count_bytes.rfind(b"PK\x05\x06")
            self.assertGreaterEqual(eocd_offset, 0)
            struct.pack_into("<HH", lied_count_bytes, eocd_offset + 8, 0, 0)
            lied_count_path.write_bytes(lied_count_bytes)
            with mock.patch.object(
                importer,
                "MAX_PRODUCT_LIBRARY_ZIP_MEMBERS",
                1,
            ), mock.patch.object(importer.zipfile, "ZipFile") as constructor:
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipArchiveError,
                    "成员数量",
                ):
                    product_library_zip_members(lied_count_path)
                constructor.assert_not_called()

    def test_zip64_supported_methods_and_compressed_totals_are_validated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip64-") as name:
            root = Path(name)

            with mock.patch.object(zipfile, "ZIP_FILECOUNT_LIMIT", 1):
                zip64_path = self._zip(
                    root,
                    [("one.jpg", b"1"), ("two.jpg", b"2")],
                )
            self.assertEqual(
                set(product_library_zip_members(zip64_path)),
                {"one.jpg", "two.jpg"},
            )

            bzip2_path = self._zip(
                root,
                [("bzip2.jpg", b"payload")],
                compression=zipfile.ZIP_BZIP2,
            )
            with self.assertRaisesRegex(
                importer.ProductLibraryZipArchiveError,
                "不支持的压缩方法",
            ):
                product_library_zip_members(bzip2_path)

            unknown_method_path = self._zip(root, [("unknown.jpg", b"payload")])
            unknown_method_bytes = bytearray(unknown_method_path.read_bytes())
            central_offset = unknown_method_bytes.find(b"PK\x01\x02")
            self.assertGreaterEqual(central_offset, 0)
            struct.pack_into("<H", unknown_method_bytes, central_offset + 10, 99)
            unknown_method_path.write_bytes(unknown_method_bytes)
            with mock.patch.object(importer.zipfile, "ZipFile") as constructor:
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipArchiveError,
                    "不支持的压缩方法",
                ):
                    product_library_zip_members(unknown_method_path)
                constructor.assert_not_called()

            compressed_path = self._zip(
                root,
                [("stored.jpg", b"12345678")],
                compression=zipfile.ZIP_STORED,
            )
            with mock.patch.object(
                importer,
                "MAX_PRODUCT_LIBRARY_ZIP_COMPRESSED_BYTES",
                7,
            ):
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipArchiveError,
                    "压缩数据总量",
                ):
                    product_library_zip_members(compressed_path)

    def test_zip_member_count_single_member_total_and_ratio_are_bounded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-limits-") as name:
            root = Path(name)

            member_zip = self._zip(
                root, [("one.jpg", b"1"), ("two.jpg", b"2"), ("three.jpg", b"3")]
            )
            with mock.patch.object(importer, "MAX_PRODUCT_LIBRARY_ZIP_MEMBERS", 2):
                with self.assertRaisesRegex(ValueError, "成员数量"):
                    product_library_zip_members(member_zip)

            single_zip = self._zip(root, [("large.jpg", b"x" * 17)])
            with mock.patch.object(importer, "MAX_PRODUCT_LIBRARY_ZIP_MEMBER_BYTES", 16):
                with self.assertRaisesRegex(ValueError, "单成员"):
                    product_library_zip_members(single_zip)

            total_zip = self._zip(
                root, [("first.jpg", b"a" * 6), ("second.jpg", b"b" * 6)]
            )
            with mock.patch.object(importer, "MAX_PRODUCT_LIBRARY_ZIP_TOTAL_BYTES", 10):
                with self.assertRaisesRegex(ValueError, "解压总量"):
                    product_library_zip_members(total_zip)

            ratio_zip = self._zip(root, [("ratio.jpg", b"0" * 4096)])
            with mock.patch.object(
                importer, "PRODUCT_LIBRARY_ZIP_RATIO_CHECK_MIN_BYTES", 1
            ), mock.patch.object(
                importer, "MAX_PRODUCT_LIBRARY_ZIP_COMPRESSION_RATIO", 2
            ):
                with self.assertRaisesRegex(ValueError, "压缩比异常"):
                    product_library_zip_members(ratio_zip)

    def test_import_streams_member_through_bounded_temp_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-stream-") as name:
            root = Path(name)
            workbook_path = root / "products.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["keycode", "产品阶段", "图片文件名"])
            worksheet.append(["ZIP-STREAM-1", "打样中", "photo.jpg"])
            workbook.save(workbook_path)
            workbook.close()

            payload = random.Random(20260820).randbytes(2 * 1024 * 1024)
            zip_path = self._zip(root, [("../../photo.jpg", payload)])
            staged_paths: list[Path] = []
            stored_hashes: list[str] = []

            def store_asset_file(**kwargs):
                self.assertNotIn("file_bytes", kwargs)
                source_path = Path(kwargs["source_path"])
                self.assertTrue(source_path.is_file())
                self.assertTrue(source_path.resolve().is_relative_to(root.resolve()))
                staged_paths.append(source_path)
                stored_hashes.append(hashlib.sha256(source_path.read_bytes()).hexdigest())
                return {"id": 1}

            summary, _log = import_product_library_from_workbook(
                workbook_path,
                zip_path,
                root,
                ProductLibraryImportDeps(
                    ensure_db=lambda: root / "products.sqlite3",
                    upsert_product=lambda *_args, **_kwargs: ({"id": 1}, True),
                    current_user_id=lambda: 1,
                    store_asset_file=store_asset_file,
                ),
            )

            self.assertEqual(summary["assets_added"], 1)
            self.assertEqual(summary["errors"], 0)
            self.assertEqual(stored_hashes, [hashlib.sha256(payload).hexdigest()])
            self.assertTrue(staged_paths)
            self.assertTrue(all(not path.exists() for path in staged_paths))

    def test_import_reuses_one_staged_member_without_double_charging_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-total-") as name:
            root = Path(name)
            workbook_path = root / "products.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["keycode", "产品阶段", "图片文件名"])
            worksheet.append(["ZIP-TOTAL-1", "打样中", "photo.jpg"])
            worksheet.append(["ZIP-TOTAL-2", "打样中", "photo.jpg"])
            workbook.save(workbook_path)
            workbook.close()

            zip_path = self._zip(root, [("photo.jpg", b"12345678")])
            stored = []
            staged_paths: list[Path] = []
            real_open = zipfile.ZipFile.open
            archive_open_count = 0

            def counted_open(archive, member, *args, **kwargs):
                nonlocal archive_open_count
                if (
                    isinstance(member, zipfile.ZipInfo)
                    and member.filename == "photo.jpg"
                ):
                    archive_open_count += 1
                return real_open(archive, member, *args, **kwargs)

            def store_asset_file(**kwargs):
                source_path = Path(kwargs["source_path"])
                staged_paths.append(source_path)
                stored.append(source_path.read_bytes())

            with mock.patch.object(
                importer, "MAX_PRODUCT_LIBRARY_ZIP_TOTAL_BYTES", 12
            ), mock.patch.object(
                zipfile.ZipFile,
                "open",
                autospec=True,
                side_effect=counted_open,
            ):
                summary, log_text = import_product_library_from_workbook(
                    workbook_path,
                    zip_path,
                    root,
                    ProductLibraryImportDeps(
                        ensure_db=lambda: root / "products.sqlite3",
                        upsert_product=lambda *_args, **_kwargs: ({"id": 1}, True),
                        current_user_id=lambda: 1,
                        store_asset_file=store_asset_file,
                    ),
                )

            self.assertEqual(stored, [b"12345678", b"12345678"])
            self.assertEqual(archive_open_count, 1)
            self.assertEqual(len(set(staged_paths)), 1)
            self.assertTrue(all(not path.exists() for path in staged_paths))
            self.assertEqual(summary["assets_added"], 2)
            self.assertEqual(summary["errors"], 0)
            self.assertEqual(log_text, "导入完成，没有错误明细。")

    def test_store_callback_failure_is_visible_and_staging_is_cleaned(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-store-fail-") as name:
            root = Path(name)
            workbook_path = self._workbook(
                root,
                [["ZIP-STORE-FAIL", "打样中", "photo.jpg"]],
            )
            zip_path = self._zip(root, [("photo.jpg", b"payload")])
            staged_paths: list[Path] = []

            def failed_store(**kwargs):
                staged_paths.append(Path(kwargs["source_path"]))
                raise RuntimeError("store callback failed")

            summary, log_text = import_product_library_from_workbook(
                workbook_path,
                zip_path,
                root,
                ProductLibraryImportDeps(
                    ensure_db=lambda: root / "products.sqlite3",
                    upsert_product=lambda *_args, **_kwargs: ({"id": 1}, True),
                    current_user_id=lambda: 1,
                    store_asset_file=failed_store,
                ),
            )

            self.assertEqual(summary["assets_added"], 0)
            self.assertEqual(summary["errors"], 1)
            self.assertIn("store callback failed", log_text)
            self.assertTrue(staged_paths)
            self.assertTrue(all(not path.exists() for path in staged_paths))
            self.assertEqual(list(root.glob(".product-library-zip-stage-*")), [])

    def test_failed_stream_is_fatal_charged_and_never_retried(self) -> None:
        class FailingStream:
            def __init__(self) -> None:
                self.calls = 0
                self.read_sizes: list[int] = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size: int) -> bytes:
                self.read_sizes.append(size)
                self.calls += 1
                if self.calls == 1:
                    return b"1234"
                raise zipfile.BadZipFile("CRC mismatch")

        with tempfile.TemporaryDirectory(prefix="product-library-zip-read-fail-") as name:
            root = Path(name)
            zip_path = self._zip(root, [("photo.jpg", b"12345678")])
            stream = FailingStream()
            with importer._open_validated_product_library_zip(zip_path) as (
                archive,
                members,
            ):
                info = members["photo.jpg"]
                with importer._ProductLibraryZipStaging(archive, root) as staging:
                    with mock.patch.object(
                        archive,
                        "open",
                        return_value=stream,
                    ) as archive_open:
                        with self.assertRaisesRegex(
                            importer.ProductLibraryZipArchiveError,
                            "读取或暂存失败",
                        ):
                            staging.stage(info)
                        self.assertEqual(staging.attempted_bytes, 8)
                        with self.assertRaisesRegex(
                            importer.ProductLibraryZipArchiveError,
                            "禁止重试",
                        ):
                            staging.stage(info)
                        archive_open.assert_called_once()
                        self.assertEqual(stream.read_sizes, [8, 4])
            self.assertEqual(list(root.glob(".product-library-zip-stage-*")), [])

    def test_archive_stream_failure_stops_the_import_batch(self) -> None:
        class FailingStream:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size: int) -> bytes:
                raise zipfile.BadZipFile("CRC mismatch")

        with tempfile.TemporaryDirectory(prefix="product-library-zip-fatal-") as name:
            root = Path(name)
            workbook_path = self._workbook(
                root,
                [
                    ["ZIP-FATAL-1", "打样中", "photo.jpg"],
                    ["ZIP-FATAL-2", "打样中", "photo.jpg"],
                ],
            )
            zip_path = self._zip(root, [("photo.jpg", b"payload")])
            real_open = zipfile.ZipFile.open
            asset_open_count = 0
            store_calls = []

            def failed_asset_open(archive, member, *args, **kwargs):
                nonlocal asset_open_count
                if (
                    isinstance(member, zipfile.ZipInfo)
                    and member.filename == "photo.jpg"
                ):
                    asset_open_count += 1
                    return FailingStream()
                return real_open(archive, member, *args, **kwargs)

            with mock.patch.object(
                zipfile.ZipFile,
                "open",
                autospec=True,
                side_effect=failed_asset_open,
            ):
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipArchiveError,
                    "读取或暂存失败",
                ):
                    import_product_library_from_workbook(
                        workbook_path,
                        zip_path,
                        root,
                        ProductLibraryImportDeps(
                            ensure_db=lambda: root / "products.sqlite3",
                            upsert_product=lambda *_args, **_kwargs: ({"id": 1}, True),
                            current_user_id=lambda: 1,
                            store_asset_file=lambda **kwargs: store_calls.append(kwargs),
                        ),
                    )

            self.assertEqual(asset_open_count, 1)
            self.assertEqual(store_calls, [])
            self.assertEqual(list(root.glob(".product-library-zip-stage-*")), [])

    def test_returned_chunk_is_charged_before_size_validation(self) -> None:
        class OversizedChunkStream:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size: int) -> bytes:
                return b"x" * 16

        with tempfile.TemporaryDirectory(prefix="product-library-zip-budget-") as name:
            root = Path(name)
            zip_path = self._zip(root, [("photo.jpg", b"12345678")])
            with mock.patch.object(
                importer,
                "MAX_PRODUCT_LIBRARY_ZIP_TOTAL_BYTES",
                12,
            ):
                with importer._open_validated_product_library_zip(zip_path) as (
                    archive,
                    members,
                ):
                    with importer._ProductLibraryZipStaging(archive, root) as staging:
                        with mock.patch.object(
                            archive,
                            "open",
                            return_value=OversizedChunkStream(),
                        ):
                            with self.assertRaisesRegex(
                                importer.ProductLibraryZipArchiveError,
                                "实际解压总量",
                            ):
                                staging.stage(members["photo.jpg"])
                            self.assertEqual(staging.attempted_bytes, 16)
            self.assertEqual(list(root.glob(".product-library-zip-stage-*")), [])

    def test_cleanup_failure_is_fail_closed_and_visible(self) -> None:
        with tempfile.TemporaryDirectory(prefix="product-library-zip-cleanup-fail-") as name:
            root = Path(name)
            workbook_path = self._workbook(
                root,
                [["ZIP-CLEANUP-FAIL", "打样中", "photo.jpg"]],
            )
            zip_path = self._zip(root, [("photo.jpg", b"payload")])
            real_unlink = Path.unlink

            def failed_stage_unlink(path: Path, *args, **kwargs):
                if any(
                    part.startswith(".product-library-zip-stage-")
                    for part in path.parts
                ):
                    raise OSError("simulated cleanup failure")
                return real_unlink(path, *args, **kwargs)

            with mock.patch.object(
                Path,
                "unlink",
                autospec=True,
                side_effect=failed_stage_unlink,
            ):
                with self.assertRaisesRegex(
                    importer.ProductLibraryZipCleanupError,
                    "暂存清理失败",
                ):
                    import_product_library_from_workbook(
                        workbook_path,
                        zip_path,
                        root,
                        ProductLibraryImportDeps(
                            ensure_db=lambda: root / "products.sqlite3",
                            upsert_product=lambda *_args, **_kwargs: ({"id": 1}, True),
                            current_user_id=lambda: 1,
                            store_asset_file=lambda **_kwargs: {"id": 1},
                        ),
                    )


if __name__ == "__main__":
    unittest.main()
