from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from product_library_store import (
    add_asset,
    add_asset_for_import,
    create_import_batch,
    create_product_for_import,
    ensure_store,
    get_asset,
    get_import_batch,
    get_product,
    get_product_by_keycode,
    list_assets,
    list_import_items,
    list_products,
    record_import_item,
    rollback_import_batch,
    soft_delete_product,
    update_import_batch,
    upsert_product,
)


HASH_A = "a" * 64
HASH_B = "b" * 64


class ProductLibraryImportSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.db_path = Path(self.temporary_directory.name) / "product_library.db"

    def _batch(self, token: str) -> dict[str, object]:
        return create_import_batch(
            self.db_path,
            batch_token=token,
            source_workbook_name=f"{token}.xlsx",
        )

    def _product(self, keycode: str = "P-001") -> dict[str, object]:
        product, created = upsert_product(
            self.db_path,
            keycode=keycode,
            name_zh="原有产品",
        )
        self.assertTrue(created)
        return product

    def test_old_schema_migrates_asset_provenance_and_import_tables(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.executescript(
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
                );
                CREATE TABLE product_assets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    asset_type TEXT NOT NULL,
                    original_name TEXT NOT NULL DEFAULT '',
                    stored_relpath TEXT NOT NULL,
                    mimetype TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    uploaded_by_user_id INTEGER,
                    created_at REAL NOT NULL
                );
                INSERT INTO products (
                    keycode, name_zh, is_active, created_at, updated_at
                ) VALUES ('OLD-001', '旧产品', 1, 1, 1);
                INSERT INTO product_assets (
                    product_id, asset_type, original_name, stored_relpath,
                    mimetype, size_bytes, sort_order, created_at
                ) VALUES (1, 'image', 'old.jpg', 'old/old.jpg',
                          'image/jpeg', 10, 1, 1);
                """
            )

        ensure_store(self.db_path)

        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            asset_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(product_assets)")
            }
            self.assertIn("sha256", asset_columns)
            self.assertIn("import_batch_id", asset_columns)
            asset = connection.execute(
                "SELECT sha256, import_batch_id FROM product_assets WHERE id = 1"
            ).fetchone()
            self.assertEqual(str(asset["sha256"]), "")
            self.assertIsNone(asset["import_batch_id"])
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("product_import_items", tables)
            indexes = {
                str(row[1]): (int(row[2]), int(row[4]))
                for row in connection.execute("PRAGMA index_list(product_assets)")
            }
            self.assertEqual(
                indexes.get("idx_product_assets_product_type_sha256"),
                (1, 1),
            )

    def test_add_asset_hash_deduplicates_without_changing_ordinary_behavior(self) -> None:
        product = self._product()
        first_batch = self._batch("batch-hash-1")
        second_batch = self._batch("batch-hash-2")

        first = add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="first.jpg",
            stored_relpath="batch-1/first.jpg",
            sha256=HASH_A,
            import_batch_id=int(first_batch["id"]),
        )
        replay = add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="second.jpg",
            stored_relpath="batch-2/second.jpg",
            sha256=HASH_A.upper(),
            import_batch_id=int(second_batch["id"]),
        )
        self.assertFalse(first["reused"])
        self.assertTrue(replay["reused"])
        self.assertEqual(first["id"], replay["id"])
        self.assertEqual(replay["stored_relpath"], "batch-1/first.jpg")
        self.assertEqual(replay["import_batch_id"], first_batch["id"])

        ordinary_one = add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="ordinary-1.jpg",
            stored_relpath="ordinary/1.jpg",
        )
        ordinary_two = add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="ordinary-2.jpg",
            stored_relpath="ordinary/2.jpg",
        )
        self.assertNotEqual(ordinary_one["id"], ordinary_two["id"])
        self.assertEqual(len(list_assets(self.db_path, product_id=int(product["id"]))), 3)

    def test_import_item_identity_is_idempotent_across_batches_and_conflicts_closed(self) -> None:
        product = self._product()
        first_batch = self._batch("batch-item-1")
        second_batch = self._batch("batch-item-2")
        asset = add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="photo.jpg",
            stored_relpath="existing/photo.jpg",
            sha256=HASH_A,
        )

        first = record_import_item(
            self.db_path,
            import_batch_id=int(first_batch["id"]),
            manifest_id="manifest-stable",
            source_item_id="asset-001",
            item_kind="asset",
            product_id=int(product["id"]),
            asset_id=int(asset["id"]),
            action="reused",
            source_sha256=HASH_A,
        )
        replay = record_import_item(
            self.db_path,
            import_batch_id=int(second_batch["id"]),
            manifest_id="manifest-stable",
            source_item_id="asset-001",
            item_kind="asset",
            product_id=int(product["id"]),
            asset_id=int(asset["id"]),
            action="reused",
            source_sha256=HASH_A,
        )
        self.assertEqual(first["id"], replay["id"])
        self.assertTrue(replay["reused"])
        second_batch_items = list_import_items(
            self.db_path,
            import_batch_id=int(second_batch["id"]),
        )
        self.assertEqual(len(second_batch_items), 1)
        self.assertEqual(second_batch_items[0]["cross_batch_reuse"], 1)

        with self.assertRaises(ValueError):
            record_import_item(
                self.db_path,
                import_batch_id=int(second_batch["id"]),
                manifest_id="manifest-stable",
                source_item_id="asset-001",
                item_kind="asset",
                product_id=int(product["id"]),
                asset_id=int(asset["id"]),
                action="reused",
                source_sha256=HASH_B,
            )

    def test_atomic_product_conflicts_never_overwrite_or_reactivate(self) -> None:
        existing = self._product("Case-Key")
        soft_delete_product(self.db_path, int(existing["id"]))
        batch = self._batch("batch-product-atomic")

        with self.assertRaises(ValueError):
            create_product_for_import(
                self.db_path,
                import_batch_id=int(batch["id"]),
                manifest_id="manifest-products",
                source_item_id="row-conflicting-keycode",
                keycode="case-key",
                name_zh="不应覆盖",
                source_sha256=HASH_A,
            )
        unchanged = get_product_by_keycode(self.db_path, "CASE-KEY")
        self.assertIsNotNone(unchanged)
        self.assertEqual(unchanged["name_zh"], "原有产品")
        self.assertFalse(unchanged["is_active"])
        self.assertEqual(list_import_items(self.db_path, import_batch_id=int(batch["id"])), [])

        created = create_product_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-products",
            source_item_id="row-new",
            keycode="NEW-001",
            name_zh="新产品",
            source_sha256=HASH_A,
        )
        self.assertTrue(created["created"])
        self.assertEqual(created["import_item"]["action"], "created")
        with self.assertRaises(ValueError):
            create_product_for_import(
                self.db_path,
                import_batch_id=int(batch["id"]),
                manifest_id="manifest-products",
                source_item_id="row-new",
                keycode="NEW-002",
                name_zh="不应落库",
                source_sha256=HASH_B,
            )
        self.assertIsNone(get_product_by_keycode(self.db_path, "NEW-002"))

    def test_rollback_deletes_only_created_records_and_is_idempotent(self) -> None:
        existing_product = self._product("EXISTING-001")
        existing_asset = add_asset(
            self.db_path,
            product_id=int(existing_product["id"]),
            asset_type="image",
            original_name="existing.jpg",
            stored_relpath="existing/existing.jpg",
            sha256=HASH_A,
        )
        batch = self._batch("batch-rollback")
        imported_product = create_product_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-rollback",
            source_item_id="product-created",
            keycode="IMPORTED-001",
            name_zh="导入产品",
            source_sha256=HASH_A,
        )
        imported_asset = add_asset_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-rollback",
            source_item_id="asset-created",
            product_id=int(imported_product["id"]),
            asset_type="image",
            original_name="created.jpg",
            stored_relpath="batch/created.jpg",
            sha256=HASH_B,
        )
        record_import_item(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-rollback",
            source_item_id="product-reused",
            item_kind="product",
            product_id=int(existing_product["id"]),
            action="reused",
            source_sha256=HASH_A,
        )
        record_import_item(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-rollback",
            source_item_id="asset-reused",
            item_kind="asset",
            product_id=int(existing_product["id"]),
            asset_id=int(existing_asset["id"]),
            action="reused",
            source_sha256=HASH_A,
        )

        result = rollback_import_batch(self.db_path, int(batch["id"]))
        self.assertEqual(result["status"], "rolled_back")
        self.assertEqual(result["products_deleted"], 1)
        self.assertEqual(result["assets_deleted"], 1)
        self.assertEqual(result["asset_relpaths"], ["batch/created.jpg"])
        self.assertIsNone(get_product(self.db_path, int(imported_product["id"])))
        self.assertIsNone(get_asset(self.db_path, int(imported_asset["id"])))
        self.assertIsNotNone(get_product(self.db_path, int(existing_product["id"])))
        self.assertIsNotNone(get_asset(self.db_path, int(existing_asset["id"])))

        replay = rollback_import_batch(self.db_path, int(batch["id"]))
        self.assertTrue(replay["already_rolled_back"])
        self.assertEqual(replay["assets_deleted"], 0)
        self.assertEqual(replay["products_deleted"], 0)
        missing = rollback_import_batch(self.db_path, 999999)
        self.assertTrue(missing["unknown_batch"])

    def test_cross_batch_reuse_blocks_creator_rollback_until_reuse_is_rolled_back(self) -> None:
        first_batch = self._batch("batch-owner")
        second_batch = self._batch("batch-reuser")
        product = create_product_for_import(
            self.db_path,
            import_batch_id=int(first_batch["id"]),
            manifest_id="manifest-shared",
            source_item_id="product-owner",
            keycode="SHARED-001",
            source_sha256=HASH_A,
        )
        asset = add_asset_for_import(
            self.db_path,
            import_batch_id=int(first_batch["id"]),
            manifest_id="manifest-shared",
            source_item_id="asset-owner",
            product_id=int(product["id"]),
            asset_type="image",
            original_name="shared.jpg",
            stored_relpath="owner/shared.jpg",
            sha256=HASH_B,
        )
        replay = add_asset_for_import(
            self.db_path,
            import_batch_id=int(second_batch["id"]),
            manifest_id="manifest-shared",
            source_item_id="asset-owner",
            product_id=int(product["id"]),
            asset_type="image",
            original_name="duplicate.jpg",
            stored_relpath="reuser/duplicate.jpg",
            sha256=HASH_B,
        )
        self.assertTrue(replay["reused"])
        self.assertEqual(replay["id"], asset["id"])

        blocked = rollback_import_batch(self.db_path, int(first_batch["id"]))
        self.assertEqual(blocked["status"], "rollback_partial")
        self.assertIsNotNone(get_product(self.db_path, int(product["id"])))
        self.assertIsNotNone(get_asset(self.db_path, int(asset["id"])))

        reused_rollback = rollback_import_batch(self.db_path, int(second_batch["id"]))
        self.assertEqual(reused_rollback["status"], "rolled_back")
        completed = rollback_import_batch(self.db_path, int(first_batch["id"]))
        self.assertEqual(completed["status"], "rolled_back")
        self.assertIsNone(get_product(self.db_path, int(product["id"])))
        self.assertIsNone(get_asset(self.db_path, int(asset["id"])))

    def test_only_started_and_processing_batches_accept_import_writes(self) -> None:
        batch = self._batch("batch-state-guard")
        product = create_product_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-state-guard",
            source_item_id="product-started",
            keycode="STATE-STARTED",
            source_sha256=HASH_A,
        )
        update_import_batch(
            self.db_path,
            int(batch["id"]),
            status="processing",
        )
        asset = add_asset_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-state-guard",
            source_item_id="asset-processing",
            product_id=int(product["id"]),
            asset_type="image",
            original_name="processing.jpg",
            stored_relpath="state/processing.jpg",
            sha256=HASH_B,
        )
        self.assertFalse(asset["reused"])

        update_import_batch(
            self.db_path,
            int(batch["id"]),
            status="success",
        )
        with self.assertRaises(ValueError):
            create_product_for_import(
                self.db_path,
                import_batch_id=int(batch["id"]),
                manifest_id="manifest-state-guard",
                source_item_id="product-after-success",
                keycode="STATE-AFTER-SUCCESS",
                source_sha256=HASH_A,
            )
        with self.assertRaises(ValueError):
            add_asset(
                self.db_path,
                product_id=int(product["id"]),
                asset_type="image",
                original_name="after-success.jpg",
                stored_relpath="state/after-success.jpg",
                sha256="c" * 64,
                import_batch_id=int(batch["id"]),
            )
        with self.assertRaises(ValueError):
            record_import_item(
                self.db_path,
                import_batch_id=int(batch["id"]),
                manifest_id="manifest-state-guard",
                source_item_id="product-reused-after-success",
                item_kind="product",
                product_id=int(product["id"]),
                action="reused",
                source_sha256=HASH_A,
            )
        self.assertIsNone(get_product_by_keycode(self.db_path, "STATE-AFTER-SUCCESS"))

        failed_batch = create_import_batch(
            self.db_path,
            batch_token="batch-state-failed",
            status="failed",
        )
        with self.assertRaises(ValueError):
            create_product_for_import(
                self.db_path,
                import_batch_id=int(failed_batch["id"]),
                manifest_id="manifest-state-failed",
                source_item_id="product-after-failed",
                keycode="STATE-AFTER-FAILED",
                source_sha256=HASH_A,
            )
        self.assertIsNone(get_product_by_keycode(self.db_path, "STATE-AFTER-FAILED"))

    def test_import_product_create_rejects_candidate_stage(self) -> None:
        batch = self._batch("batch-candidate-stage-rejected")

        with self.assertRaisesRegex(ValueError, "请使用候选素材池"):
            create_product_for_import(
                self.db_path,
                import_batch_id=int(batch["id"]),
                manifest_id="manifest-candidate-stage-rejected",
                source_item_id="product-candidate-stage-rejected",
                keycode="CANDIDATE-STAGE-REJECTED",
                lifecycle_status="candidate",
                source_sha256=HASH_A,
            )

        self.assertIsNone(get_product_by_keycode(self.db_path, "CANDIDATE-STAGE-REJECTED"))

    def test_completed_batch_rollback_preserves_manually_promoted_product(self) -> None:
        batch = self._batch("batch-completed-promoted")
        product = create_product_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-completed-promoted",
            source_item_id="product-promoted",
            keycode="PROMOTED-001",
            name_zh="导入产品",
            lifecycle_status="sampling",
            source_sha256=HASH_A,
        )
        asset = add_asset_for_import(
            self.db_path,
            import_batch_id=int(batch["id"]),
            manifest_id="manifest-completed-promoted",
            source_item_id="asset-promoted",
            product_id=int(product["id"]),
            asset_type="image",
            original_name="promoted.png",
            stored_relpath="promoted/asset.png",
            sha256=HASH_B,
        )
        update_import_batch(
            self.db_path,
            int(batch["id"]),
            status="completed",
        )
        updated, created = upsert_product(
            self.db_path,
            keycode="PROMOTED-001",
            name_zh="客户确认出货",
            lifecycle_status="shipped",
        )
        self.assertFalse(created)
        self.assertEqual(updated["lifecycle_status"], "shipped")

        result = rollback_import_batch(self.db_path, int(batch["id"]))

        self.assertEqual(result["status"], "rollback_partial")
        self.assertEqual(result["products_deleted"], 0)
        self.assertEqual(result["products_preserved"], 1)
        self.assertEqual(result["assets_deleted"], 0)
        self.assertEqual(result["assets_preserved"], 1)
        preserved = get_product(self.db_path, int(product["id"]))
        self.assertIsNotNone(preserved)
        self.assertIsNotNone(get_asset(self.db_path, int(asset["id"])))
        self.assertEqual(preserved["lifecycle_status"], "shipped")
        self.assertEqual(preserved["name_zh"], "客户确认出货")

    def test_terminal_batch_cannot_be_reopened(self) -> None:
        batch = self._batch("batch-terminal-transition")
        update_import_batch(
            self.db_path,
            int(batch["id"]),
            status="completed",
        )
        with self.assertRaisesRegex(ValueError, "不能从 completed"):
            update_import_batch(
                self.db_path,
                int(batch["id"]),
                status="processing",
            )
        stored = get_import_batch(self.db_path, int(batch["id"]))
        self.assertIsNotNone(stored)
        self.assertEqual(stored["status"], "completed")
        with self.assertRaises(ValueError):
            create_product_for_import(
                self.db_path,
                import_batch_id=int(batch["id"]),
                manifest_id="manifest-terminal-transition",
                source_item_id="product-after-completed",
                keycode="TERMINAL-001",
                lifecycle_status="sampling",
                source_sha256=HASH_A,
            )
        self.assertIsNone(get_product_by_keycode(self.db_path, "TERMINAL-001"))

    def test_rollback_preserves_changed_or_missing_import_targets(self) -> None:
        changed_batch = self._batch("batch-changed-asset")
        changed_product = create_product_for_import(
            self.db_path,
            import_batch_id=int(changed_batch["id"]),
            manifest_id="manifest-changed-asset",
            source_item_id="product-changed-asset",
            keycode="CHANGED-ASSET-001",
            lifecycle_status="sampling",
            source_sha256=HASH_A,
        )
        changed_asset = add_asset_for_import(
            self.db_path,
            import_batch_id=int(changed_batch["id"]),
            manifest_id="manifest-changed-asset",
            source_item_id="asset-changed",
            product_id=int(changed_product["id"]),
            asset_type="image",
            original_name="changed.png",
            stored_relpath="changed/asset.png",
            sha256=HASH_B,
            mimetype="image/png",
            size_bytes=100,
        )
        update_import_batch(self.db_path, int(changed_batch["id"]), status="completed")

        changed_result = rollback_import_batch(
            self.db_path,
            int(changed_batch["id"]),
            asset_unchanged=lambda _asset: False,
        )

        self.assertEqual(changed_result["status"], "rollback_partial")
        self.assertEqual(changed_result["assets_preserved"], 1)
        self.assertEqual(changed_result["products_preserved"], 1)
        self.assertIsNotNone(get_asset(self.db_path, int(changed_asset["id"])))
        self.assertIsNotNone(get_product(self.db_path, int(changed_product["id"])))

        missing_batch = self._batch("batch-missing-asset")
        missing_product = create_product_for_import(
            self.db_path,
            import_batch_id=int(missing_batch["id"]),
            manifest_id="manifest-missing-asset",
            source_item_id="product-missing-asset",
            keycode="MISSING-ASSET-001",
            lifecycle_status="sampling",
            source_sha256=HASH_A,
        )
        missing_asset = add_asset_for_import(
            self.db_path,
            import_batch_id=int(missing_batch["id"]),
            manifest_id="manifest-missing-asset",
            source_item_id="asset-missing",
            product_id=int(missing_product["id"]),
            asset_type="image",
            original_name="missing.png",
            stored_relpath="missing/asset.png",
            sha256=HASH_B,
        )
        update_import_batch(self.db_path, int(missing_batch["id"]), status="completed")
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("DELETE FROM product_assets WHERE id = ?", (int(missing_asset["id"]),))

        missing_result = rollback_import_batch(self.db_path, int(missing_batch["id"]))

        self.assertEqual(missing_result["status"], "rollback_partial")
        self.assertEqual(missing_result["assets_preserved"], 1)
        self.assertEqual(missing_result["products_preserved"], 1)
        self.assertIsNotNone(get_product(self.db_path, int(missing_product["id"])))


if __name__ == "__main__":
    unittest.main()
