from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from portal_tools.product_library import candidate_service
from portal_tools.product_library.candidate_service import (
    CandidatePromotionConflictError,
    CandidatePromotionRecoveryError,
    ensure_candidate_promotion_store,
    get_candidate_promotion_operation,
    promote_candidate_to_product,
)
from portal_tools.product_library.candidate_store import (
    add_candidate_asset,
    create_candidate_blob,
    create_candidate_item,
    ensure_candidate_store,
    get_candidate_item,
)
from product_library_store import (
    create_category,
    delete_asset,
    ensure_store,
    get_product,
    get_product_by_keycode,
    list_assets,
    list_products,
    soft_delete_product,
    upsert_product,
)


class CandidatePromotionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.base = Path(self.temporary_directory.name)
        self.db_path = self.base / "product-library.db"
        self.candidate_root = self.base / "candidate-assets"
        self.product_root = self.base / "product-assets"
        self.candidate_root.mkdir()
        self.product_root.mkdir()
        ensure_store(self.db_path)
        ensure_candidate_store(self.db_path)
        self.category = create_category(
            self.db_path,
            name="午餐包",
            aliases=["lunch bag"],
            user_id=7,
        )

    def _candidate(self, *contents: bytes) -> tuple[dict, list[dict], list[Path]]:
        asset_rows: list[dict] = []
        source_paths: list[Path] = []
        digests: list[str] = []
        for index, content in enumerate(contents):
            digest = hashlib.sha256(content).hexdigest()
            digests.append(digest)
            relative = Path("candidate_pool") / "blobs" / digest[:2] / f"{digest}.png"
            source = self.candidate_root / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(content)
            create_candidate_blob(
                self.db_path,
                sha256=digest,
                stored_relpath=relative.as_posix(),
                mimetype="image/png",
                size_bytes=len(content),
                width=20,
                height=30,
            )
            source_paths.append(source)
        content_hash = hashlib.sha256(
            "\n".join(sorted(digests)).encode("ascii")
        ).hexdigest()
        candidate = create_candidate_item(
            self.db_path,
            content_hash=content_hash,
            category_id=int(self.category["id"]),
            category_source="ai",
            category_confidence=None,
        )
        for index, digest in enumerate(digests):
            asset_rows.append(
                add_candidate_asset(
                    self.db_path,
                    candidate_id=candidate["id"],
                    blob_sha256=digest,
                    asset_role="image",
                    original_name=f"source-{index + 1}.png",
                    sort_order=index,
                )
            )
        return candidate, asset_rows, source_paths

    def _promote(self, candidate_id: str, *, token: str = "promote-001", **overrides):
        values = {
            "db_path": self.db_path,
            "candidate_asset_root": self.candidate_root,
            "product_asset_root": self.product_root,
            "candidate_id": candidate_id,
            "operation_token": token,
            "keycode": "REAL-001",
            "name": "保温午餐包",
            "name_en": "Insulated Lunch Bag",
            "barcode": "690000000001",
            "material": "RPET",
            "price": "12.50",
            "category": "lunch bag",
            "stage": "sampling",
            "user_id": 9,
        }
        values.update(overrides)
        return promote_candidate_to_product(**values)

    def _scalar(self, sql: str, params: tuple[object, ...] = ()) -> object:
        with closing(sqlite3.connect(self.db_path)) as connection:
            row = connection.execute(sql, params).fetchone()
        return row[0] if row is not None else None

    def test_success_copies_selected_images_and_commits_every_record_together(
        self,
    ) -> None:
        candidate, candidate_assets, source_paths = self._candidate(
            b"first-image-bytes", b"second-image-bytes"
        )

        result = self._promote(
            candidate["id"],
            selected_asset_ids=[candidate_assets[1]["id"], candidate_assets[0]["id"]],
        )

        self.assertFalse(result["reused"])
        self.assertEqual(result["status"], "completed")
        product = get_product(self.db_path, int(result["product_id"]))
        self.assertEqual(product["keycode"], "REAL-001")
        self.assertEqual(product["name_zh"], "保温午餐包")
        self.assertEqual(product["barcode"], "690000000001")
        self.assertEqual(product["material"], "RPET")
        self.assertEqual(product["price"], "12.50")
        self.assertEqual(product["lifecycle_status"], "sampling")
        self.assertEqual(product["category_id"], int(self.category["id"]))
        self.assertEqual(product["category_source"], "manual")

        product_assets = list_assets(self.db_path, product_id=int(result["product_id"]))
        self.assertEqual(
            [item["sha256"] for item in product_assets],
            [
                candidate_assets[1]["blob_sha256"],
                candidate_assets[0]["blob_sha256"],
            ],
        )
        self.assertEqual([item["sort_order"] for item in product_assets], [0, 1])
        for product_asset in product_assets:
            copied = self.product_root / product_asset["stored_relpath"]
            self.assertTrue(copied.is_file())
            matching_source = next(
                path
                for path in source_paths
                if hashlib.sha256(path.read_bytes()).hexdigest()
                == product_asset["sha256"]
            )
            self.assertEqual(copied.read_bytes(), matching_source.read_bytes())
            self.assertNotEqual(copied.resolve(), matching_source.resolve())
            self.assertNotEqual(os.stat(copied).st_ino, os.stat(matching_source).st_ino)

        promoted = get_candidate_item(self.db_path, candidate["id"])
        self.assertEqual(promoted["status"], "promoted")
        self.assertEqual(len(promoted["product_links"]), 1)
        self.assertEqual(
            promoted["product_links"][0]["product_id"], result["product_id"]
        )
        operation = get_candidate_promotion_operation(self.db_path, "promote-001")
        self.assertEqual(operation["status"], "completed")
        self.assertEqual(operation["product_id"], result["product_id"])
        self.assertEqual(len(operation["copied_files"]), 2)
        self.assertEqual(self._scalar("PRAGMA foreign_key_check"), None)

    def test_same_operation_token_is_idempotent_and_changed_payload_is_rejected(
        self,
    ) -> None:
        candidate, assets, _sources = self._candidate(b"idempotent-image")
        first = self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])
        second = self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])

        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["product_id"], second["product_id"])
        self.assertEqual(len(list_products(self.db_path, include_inactive=True)), 1)
        self.assertEqual(len(list_assets(self.db_path)), 1)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM candidate_product_links"), 1
        )

        with self.assertRaisesRegex(CandidatePromotionConflictError, "操作令牌"):
            self._promote(
                candidate["id"],
                selected_asset_ids=[assets[0]["id"]],
                price="99.99",
            )
        unchanged = get_product(self.db_path, int(first["product_id"]))
        self.assertEqual(unchanged["price"], "12.50")

    def test_completed_replay_with_cleared_category_fails_as_recovery_error(
        self,
    ) -> None:
        candidate, assets, _sources = self._candidate(b"category-cleared")
        result = self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE products SET category_id = NULL WHERE id = ?",
                (int(result["product_id"]),),
            )
            connection.commit()

        with self.assertRaisesRegex(
            CandidatePromotionRecoveryError, "正式产品资料已变化"
        ):
            self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])

    def test_concurrent_double_click_creates_exactly_one_product(self) -> None:
        candidate, assets, _sources = self._candidate(b"double-click-image")
        ensure_candidate_promotion_store(self.db_path)

        def submit() -> dict:
            return self._promote(
                candidate["id"],
                token="double-click-token",
                selected_asset_ids=[assets[0]["id"]],
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: submit(), range(2)))

        self.assertEqual(
            {result["product_id"] for result in results}, {results[0]["product_id"]}
        )
        self.assertEqual(sorted(result["reused"] for result in results), [False, True])
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 1)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM product_assets"), 1)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM candidate_product_links"), 1
        )

    def test_unicode_tokens_distinct_to_sqlite_nocase_use_distinct_copy_paths(
        self,
    ) -> None:
        shared = b"shared-candidate-image"
        first_candidate, first_assets, _first_sources = self._candidate(
            shared, b"first-variant"
        )
        second_candidate, second_assets, _second_sources = self._candidate(
            shared, b"second-variant"
        )

        first = self._promote(
            first_candidate["id"],
            token="unicode-ß",
            keycode="UNICODE-001",
            selected_asset_ids=[first_assets[0]["id"]],
        )
        second = self._promote(
            second_candidate["id"],
            token="unicode-ss",
            keycode="UNICODE-002",
            selected_asset_ids=[second_assets[0]["id"]],
        )

        first_asset = list_assets(self.db_path, product_id=first["product_id"])[0]
        second_asset = list_assets(self.db_path, product_id=second["product_id"])[0]
        self.assertEqual(first_asset["sha256"], second_asset["sha256"])
        self.assertNotEqual(
            first_asset["stored_relpath"], second_asset["stored_relpath"]
        )
        first_path = self.product_root / first_asset["stored_relpath"]
        second_path = self.product_root / second_asset["stored_relpath"]
        self.assertEqual(first_path.read_bytes(), shared)
        self.assertEqual(second_path.read_bytes(), shared)
        self.assertNotEqual(os.stat(first_path).st_ino, os.stat(second_path).st_ino)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM candidate_promotion_operations"), 2
        )

    def test_existing_keycode_never_overwrites_even_when_existing_product_is_inactive(
        self,
    ) -> None:
        existing, created = upsert_product(
            self.db_path,
            keycode="REAL-001",
            name_zh="原正式产品",
            material="不可覆盖",
            lifecycle_status="shipped",
        )
        self.assertTrue(created)
        soft_delete_product(self.db_path, int(existing["id"]), user_id=1)
        candidate, assets, sources = self._candidate(b"conflict-image")

        with self.assertRaisesRegex(CandidatePromotionConflictError, "keycode"):
            self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])

        unchanged = get_product_by_keycode(self.db_path, "REAL-001")
        self.assertEqual(unchanged["id"], existing["id"])
        self.assertEqual(unchanged["name_zh"], "原正式产品")
        self.assertEqual(unchanged["material"], "不可覆盖")
        self.assertFalse(unchanged["is_active"])
        self.assertEqual(
            get_candidate_item(self.db_path, candidate["id"])["status"], "active"
        )
        self.assertTrue(sources[0].is_file())
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM candidate_product_links"), 0
        )
        operation = get_candidate_promotion_operation(self.db_path, "promote-001")
        self.assertEqual(operation["status"], "failed")

    def test_transaction_failure_rolls_back_db_and_same_token_retries_from_copied_files(
        self,
    ) -> None:
        candidate, assets, sources = self._candidate(b"rollback-image")

        def fail_after_product_insert(name: str) -> None:
            if name == "after_product_insert":
                raise RuntimeError("injected transaction failure")

        with patch.object(
            candidate_service, "_checkpoint", side_effect=fail_after_product_insert
        ):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])

        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 0)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM product_assets"), 0)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM candidate_product_links"), 0
        )
        self.assertEqual(
            get_candidate_item(self.db_path, candidate["id"])["status"], "active"
        )
        operation = get_candidate_promotion_operation(self.db_path, "promote-001")
        self.assertEqual(operation["status"], "failed")
        copied_path = self.product_root / operation["copied_files"][0]["stored_relpath"]
        self.assertTrue(copied_path.is_file())
        self.assertTrue(sources[0].is_file())

        retried = self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])
        self.assertFalse(retried["reused"])
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 1)
        self.assertEqual(copied_path.read_bytes(), sources[0].read_bytes())

    def test_abrupt_interruption_leaves_resumable_journal_and_retry_completes(
        self,
    ) -> None:
        candidate, assets, _sources = self._candidate(b"crash-recovery-image")

        def interrupt(name: str) -> None:
            if name == "after_files_ready":
                raise KeyboardInterrupt("simulated process interruption")

        with patch.object(candidate_service, "_checkpoint", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._promote(
                    candidate["id"],
                    token="crash-token",
                    selected_asset_ids=[assets[0]["id"]],
                )

        operation = get_candidate_promotion_operation(self.db_path, "crash-token")
        self.assertEqual(operation["status"], "files_ready")
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 0)
        self.assertEqual(
            get_candidate_item(self.db_path, candidate["id"])["status"], "active"
        )

        recovered = self._promote(
            candidate["id"],
            token="crash-token",
            selected_asset_ids=[assets[0]["id"]],
        )
        self.assertEqual(recovered["status"], "completed")
        self.assertFalse(recovered["reused"])
        self.assertEqual(
            get_candidate_promotion_operation(self.db_path, "crash-token")["status"],
            "completed",
        )

    def test_corrupted_operation_copy_is_never_overwritten_during_recovery(
        self,
    ) -> None:
        candidate, assets, sources = self._candidate(b"conservative-recovery")

        def interrupt(name: str) -> None:
            if name == "after_files_ready":
                raise KeyboardInterrupt("simulated process interruption")

        with patch.object(candidate_service, "_checkpoint", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._promote(
                    candidate["id"],
                    token="corrupt-copy-token",
                    selected_asset_ids=[assets[0]["id"]],
                )
        operation = get_candidate_promotion_operation(
            self.db_path, "corrupt-copy-token"
        )
        copied_path = self.product_root / operation["copied_files"][0]["stored_relpath"]
        copied_path.write_bytes(b"x" * copied_path.stat().st_size)

        with self.assertRaisesRegex(CandidatePromotionRecoveryError, "SHA-256"):
            self._promote(
                candidate["id"],
                token="corrupt-copy-token",
                selected_asset_ids=[assets[0]["id"]],
            )

        self.assertEqual(copied_path.read_bytes(), b"x" * copied_path.stat().st_size)
        self.assertEqual(sources[0].read_bytes(), b"conservative-recovery")
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 0)
        self.assertEqual(
            get_candidate_promotion_operation(self.db_path, "corrupt-copy-token")[
                "status"
            ],
            "recovery_required",
        )

    def test_tampered_or_symlinked_candidate_blob_fails_closed(self) -> None:
        candidate, assets, sources = self._candidate(b"trusted-image")
        sources[0].write_bytes(b"changed")
        with self.assertRaisesRegex(CandidatePromotionRecoveryError, "大小|SHA"):
            self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 0)

        candidate2, assets2, sources2 = self._candidate(b"symlink-image")
        actual = sources2[0].with_suffix(".actual")
        sources2[0].rename(actual)
        sources2[0].symlink_to(actual)
        with self.assertRaisesRegex(CandidatePromotionRecoveryError, "符号链接"):
            self._promote(
                candidate2["id"],
                token="symlink-token",
                keycode="REAL-002",
                selected_asset_ids=[assets2[0]["id"]],
            )
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM products"), 0)

    def test_stage_gate_rejects_candidate_and_default_is_sampling(self) -> None:
        candidate, assets, _sources = self._candidate(b"stage-image")
        with self.assertRaisesRegex(ValueError, "打样中.*已出货"):
            self._promote(
                candidate["id"],
                stage="candidate",
                selected_asset_ids=[assets[0]["id"]],
            )
        for invalid_stage in (False, 0):
            with self.subTest(stage=invalid_stage):
                with self.assertRaisesRegex(ValueError, "打样中.*已出货"):
                    self._promote(
                        candidate["id"],
                        stage=invalid_stage,
                        selected_asset_ids=[assets[0]["id"]],
                    )
        result = self._promote(
            candidate["id"],
            stage="",
            selected_asset_ids=[assets[0]["id"]],
        )
        self.assertEqual(result["product"]["lifecycle_status"], "sampling")

    def test_deleting_formal_product_asset_never_removes_candidate_original(
        self,
    ) -> None:
        candidate, assets, sources = self._candidate(b"independent-copy")
        result = self._promote(candidate["id"], selected_asset_ids=[assets[0]["id"]])
        formal_asset = list_assets(self.db_path, product_id=result["product_id"])[0]
        formal_path = self.product_root / formal_asset["stored_relpath"]
        source_inode = os.stat(sources[0]).st_ino

        deleted = delete_asset(self.db_path, int(formal_asset["id"]), user_id=3)
        formal_path.unlink()
        soft_delete_product(self.db_path, int(result["product_id"]), user_id=3)

        self.assertEqual(deleted["sha256"], assets[0]["blob_sha256"])
        self.assertFalse(formal_path.exists())
        self.assertTrue(sources[0].is_file())
        self.assertEqual(os.stat(sources[0]).st_ino, source_inode)
        candidate_after = get_candidate_item(self.db_path, candidate["id"])
        self.assertEqual(candidate_after["status"], "promoted")
        self.assertEqual(
            candidate_after["assets"][0]["blob_sha256"], assets[0]["blob_sha256"]
        )
        self.assertFalse(get_product(self.db_path, result["product_id"])["is_active"])


if __name__ == "__main__":
    unittest.main()
