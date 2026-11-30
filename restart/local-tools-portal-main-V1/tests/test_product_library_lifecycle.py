from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook

from portal_tools.product_library.candidate_store import (
    create_candidate_item,
    ensure_candidate_store,
    get_candidate_item,
    set_candidate_category,
)
from portal_tools.product_library.importer import (
    ProductLibraryImportDeps,
    import_product_library_from_workbook,
    product_library_category,
)
from portal_tools.product_library.view_model import (
    PRODUCT_LIBRARY_LIFECYCLE_OPTIONS,
    PRODUCT_LIBRARY_TEMPLATE_HEADERS,
)
from product_library_store import (
    create_category,
    ensure_store,
    get_product,
    list_products,
    merge_category,
    product_stats,
    resolve_category,
    set_product_category,
    update_category,
    update_product,
    upsert_product,
)


class ProductLibraryLifecycleTests(unittest.TestCase):
    def test_legacy_products_migrate_to_sampling(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            with closing(sqlite3.connect(db_path)) as connection, connection:
                connection.execute(
                    """
                    CREATE TABLE products (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        keycode TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        name_zh TEXT NOT NULL DEFAULT '',
                        name_en TEXT NOT NULL DEFAULT '',
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_by_user_id INTEGER,
                        updated_by_user_id INTEGER,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO products (keycode, name_zh, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    ("LEGACY-001", "旧产品", 1.0, 1.0),
                )

            ensure_store(db_path)
            products = list_products(db_path)

            self.assertEqual(len(products), 1)
            self.assertEqual(products[0]["lifecycle_status"], "sampling")
            self.assertEqual(product_stats(db_path)["sampling_total"], 1)

    def test_products_can_be_filtered_and_moved_between_categories(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            default_sampling, _ = upsert_product(db_path, keycode="DEFAULT-SAMPLE-001")
            legacy_candidate, _ = upsert_product(db_path, keycode="CANDIDATE-001")
            sampling, _ = upsert_product(db_path, keycode="SAMPLE-001", lifecycle_status="sampling")
            shipped, _ = upsert_product(db_path, keycode="SHIP-001", lifecycle_status="shipped")
            with closing(sqlite3.connect(db_path)) as connection, connection:
                connection.execute(
                    "UPDATE products SET lifecycle_status = 'candidate' WHERE id = ?",
                    (int(legacy_candidate["id"]),),
                )

            self.assertEqual(default_sampling["lifecycle_status"], "sampling")
            self.assertEqual(get_product(db_path, int(legacy_candidate["id"]))["lifecycle_status"], "candidate")
            self.assertEqual(
                [item["id"] for item in list_products(db_path, lifecycle_status="candidate")],
                [legacy_candidate["id"]],
            )
            self.assertEqual(product_stats(db_path)["candidate_total"], 1)
            self.assertEqual(
                {item["id"] for item in list_products(db_path, lifecycle_status="sampling")},
                {default_sampling["id"], sampling["id"]},
            )
            self.assertEqual([item["id"] for item in list_products(db_path, lifecycle_status="shipped")], [shipped["id"]])
            self.assertEqual(product_stats(db_path)["sampling_total"], 2)
            self.assertEqual(product_stats(db_path)["shipped_total"], 1)

            updated = update_product(
                db_path,
                int(sampling["id"]),
                keycode="SAMPLE-001",
                lifecycle_status="shipped",
            )
            self.assertEqual(updated["lifecycle_status"], "shipped")
            self.assertEqual(product_stats(db_path)["sampling_total"], 1)
            self.assertEqual(product_stats(db_path)["shipped_total"], 2)

            preserved = update_product(
                db_path,
                int(legacy_candidate["id"]),
                keycode="CANDIDATE-001",
                name_zh="历史候选",
            )
            self.assertEqual(preserved["lifecycle_status"], "candidate")
            with self.assertRaisesRegex(ValueError, "请使用候选素材池"):
                upsert_product(db_path, keycode="NEW-CANDIDATE-001", lifecycle_status="candidate")
            with self.assertRaisesRegex(ValueError, "请使用候选素材池"):
                update_product(
                    db_path,
                    int(sampling["id"]),
                    keycode="SAMPLE-001",
                    lifecycle_status="candidate",
                )

    def test_category_values_are_fail_closed(self) -> None:
        self.assertIn("产品阶段", PRODUCT_LIBRARY_TEMPLATE_HEADERS)
        self.assertIn("产品品类", PRODUCT_LIBRARY_TEMPLATE_HEADERS)
        self.assertEqual(
            [item["key"] for item in PRODUCT_LIBRARY_LIFECYCLE_OPTIONS],
            ["sampling", "shipped"],
        )
        for candidate_value in ("候选选品", "候选", "candidate"):
            with self.subTest(candidate_value=candidate_value):
                with self.assertRaisesRegex(ValueError, "请使用候选素材池"):
                    product_library_category(candidate_value)
        self.assertEqual(product_library_category("打样中"), "sampling")
        self.assertEqual(product_library_category("已出货"), "shipped")
        self.assertIsNone(product_library_category(""))
        with self.assertRaisesRegex(ValueError, "只能填写"):
            product_library_category("生产中")

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            with self.assertRaisesRegex(ValueError, "只能是"):
                upsert_product(db_path, keycode="INVALID-001", lifecycle_status="production")

    def test_products_support_stable_pagination_and_unlimited_export_reads(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            for index in range(55):
                upsert_product(db_path, keycode=f"PAGE-{index:03d}", lifecycle_status="shipped")

            first_page = list_products(db_path, lifecycle_status="shipped", limit=48, offset=0)
            second_page = list_products(db_path, lifecycle_status="shipped", limit=48, offset=48)
            all_products = list_products(db_path, lifecycle_status="shipped", limit=None)

            self.assertEqual(len(first_page), 48)
            self.assertEqual(len(second_page), 7)
            self.assertEqual(len(all_products), 55)
            self.assertFalse({item["id"] for item in first_page} & {item["id"] for item in second_page})

    def test_categories_support_aliases_rename_merge_and_manual_protection(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            drinkware = create_category(db_path, name="杯子", aliases="水杯, cup")
            bottle = create_category(db_path, name="水瓶", aliases="bottle")
            with self.assertRaisesRegex(ValueError, "别名已经存在"):
                create_category(db_path, name="马克杯", aliases="cup")
            product, _ = upsert_product(
                db_path,
                keycode="CATEGORY-001",
                category_id=int(bottle["id"]),
                category_source="manual",
            )

            renamed = update_category(
                db_path,
                int(drinkware["id"]),
                name="饮具",
                aliases="杯子, 水杯, cup",
            )
            self.assertEqual(resolve_category(db_path, "水杯")["id"], renamed["id"])

            merged = merge_category(db_path, int(bottle["id"]), int(renamed["id"]))
            refreshed = get_product(db_path, int(product["id"]))
            self.assertEqual(refreshed["category_id"], merged["id"])
            self.assertEqual(refreshed["category_source"], "manual")
            self.assertEqual(resolve_category(db_path, "bottle")["id"], merged["id"])

            protected = set_product_category(
                db_path,
                int(product["id"]),
                category_id=None,
                source="ai",
                preserve_manual=True,
            )
            self.assertEqual(protected["category_id"], merged["id"])

    def test_category_changes_migrate_and_reindex_candidate_pool(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            drinkware = create_category(db_path, name="杯子", aliases="cup")
            bottle = create_category(db_path, name="水瓶", aliases="bottle")
            lunchbox = create_category(db_path, name="饭盒", aliases="lunch box")
            ensure_candidate_store(db_path)
            target_candidate = create_candidate_item(
                db_path,
                content_hash="1" * 64,
                category_id=int(drinkware["id"]),
                category_source="ai",
                category_confidence=0.8,
                category_evidence=["视觉分类"],
            )
            source_candidate = create_candidate_item(
                db_path,
                content_hash="2" * 64,
                category_id=int(bottle["id"]),
                category_source="manual",
                category_confidence=None,
                category_evidence=["人工确认"],
            )
            with closing(sqlite3.connect(db_path)) as connection, connection:
                connection.execute(
                    """
                    UPDATE candidate_search_profiles
                    SET index_status = 'ready', error_message = '旧错误', claimed_at = 99,
                        claim_token = 'old-token', claim_source_hash = ?
                    """,
                    ("a" * 64,),
                )

            renamed = update_category(
                db_path,
                int(drinkware["id"]),
                name="饮具",
                aliases="杯子, cup",
            )
            with closing(sqlite3.connect(db_path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                target_profile = connection.execute(
                    "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?",
                    (target_candidate["id"],),
                ).fetchone()
                source_profile = connection.execute(
                    "SELECT * FROM candidate_search_profiles WHERE candidate_id = ?",
                    (source_candidate["id"],),
                ).fetchone()
            self.assertEqual(target_profile["index_status"], "pending")
            self.assertEqual(target_profile["error_message"], "")
            self.assertEqual(target_profile["claimed_at"], 0)
            self.assertEqual(target_profile["claim_token"], "")
            self.assertEqual(target_profile["claim_source_hash"], "")
            self.assertEqual(source_profile["index_status"], "ready")

            merged = merge_category(db_path, int(bottle["id"]), int(renamed["id"]), user_id=7)
            refreshed = get_candidate_item(db_path, source_candidate["id"])
            self.assertEqual(refreshed["category_id"], merged["id"])
            self.assertEqual(refreshed["category_source"], "manual")
            self.assertIsNone(refreshed["category_confidence"])
            self.assertEqual(refreshed["category_evidence"], ["人工确认"])
            self.assertEqual(refreshed["updated_by_user_id"], 7)
            with closing(sqlite3.connect(db_path)) as connection, connection:
                statuses = {
                    row[0]: row[1]
                    for row in connection.execute(
                        "SELECT candidate_id, index_status FROM candidate_search_profiles"
                    ).fetchall()
                }
            self.assertEqual(statuses[target_candidate["id"]], "pending")
            self.assertEqual(statuses[source_candidate["id"]], "pending")

            protected = set_candidate_category(
                db_path,
                source_candidate["id"],
                category_id=int(lunchbox["id"]),
                source="ai",
                confidence=0.95,
                evidence=["AI 建议"],
            )
            self.assertTrue(protected["protected"])
            self.assertEqual(protected["category_id"], merged["id"])
            self.assertEqual(protected["category_source"], "manual")

    def test_category_changes_remain_compatible_without_candidate_pool(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "product_library.db"
            source = create_category(db_path, name="旧品类")
            target = create_category(db_path, name="新品类")
            with closing(sqlite3.connect(db_path)) as connection, connection:
                candidate_tables = connection.execute(
                    """
                    SELECT COUNT(*) FROM sqlite_master
                    WHERE type = 'table' AND name LIKE 'candidate_%'
                    """
                ).fetchone()[0]
            self.assertEqual(candidate_tables, 0)

            renamed = update_category(db_path, int(target["id"]), name="目标品类")
            merged = merge_category(db_path, int(source["id"]), int(renamed["id"]))
            self.assertEqual(merged["name"], "目标品类")
            self.assertEqual(resolve_category(db_path, "旧品类")["id"], merged["id"])

    def test_new_and_legacy_workbooks_import_stage_and_category(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_path = root / "product_library.db"
            create_category(db_path, name="杯子", aliases="水杯, cup")
            workbook_path = root / "产品资料.xlsx"
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["keycode", "产品分类", "产品阶段", "产品品类", "中文品名"])
            worksheet.append(["LEGACY-SHIPPED", "已出货", "", "水杯", "旧模板产品"])
            worksheet.append(["NEW-CANDIDATE", "", "候选选品", "杯子", "新模板产品"])
            worksheet.append(["DEFAULT-SAMPLING", "", "", "杯子", "普通上传产品"])
            workbook.save(workbook_path)
            workbook.close()

            summary, log = import_product_library_from_workbook(
                workbook_path,
                None,
                root,
                ProductLibraryImportDeps(
                    ensure_db=lambda: db_path,
                    upsert_product=upsert_product,
                    current_user_id=lambda: 1,
                    store_asset_file=lambda **_kwargs: {},
                    resolve_category=resolve_category,
                ),
            )
            products = {item["keycode"]: item for item in list_products(db_path)}

            self.assertEqual(summary["created"], 2)
            self.assertEqual(summary["errors"], 1)
            self.assertEqual(products["LEGACY-SHIPPED"]["lifecycle_status"], "shipped")
            self.assertNotIn("NEW-CANDIDATE", products)
            self.assertIn("请使用候选素材池", log)
            self.assertEqual(products["DEFAULT-SAMPLING"]["lifecycle_status"], "sampling")
            self.assertEqual(products["LEGACY-SHIPPED"]["category_name"], "杯子")


if __name__ == "__main__":
    unittest.main()
