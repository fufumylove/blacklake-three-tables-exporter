from __future__ import annotations

import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from portal_tools.product_library.candidate_store import (
    CandidateConflictError,
    CandidateProtectedError,
    add_candidate_asset,
    add_candidate_source,
    add_candidate_tag,
    candidate_stats,
    claim_candidate_for_index,
    create_candidate_blob,
    create_candidate_for_import,
    create_candidate_import_batch,
    create_candidate_item,
    ensure_candidate_store,
    get_candidate_import_batch_by_manifest,
    get_candidate_item,
    link_candidate_to_product,
    list_candidate_items,
    list_candidate_tags,
    list_manual_candidate_tag_history,
    mark_candidate_index_failed,
    rollback_candidate_import_batch,
    restart_candidate_import_batch,
    revise_manual_candidate_tag,
    save_candidate_profile,
    search_candidate_fts,
    set_candidate_category,
    set_candidate_status,
    update_candidate_import_batch,
    validate_candidate_import_batch,
)
from product_library_store import (
    add_asset,
    create_category,
    ensure_store,
    get_product,
    upsert_product,
)


def _digest(character: str) -> str:
    return character * 64


class CandidatePoolStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "product-library.db"
        ensure_store(self.db_path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _schema(self, table: str) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            return [tuple(row) for row in connection.execute(f"PRAGMA table_info({table})")]

    def _rows(self, table: str) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            return [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")]

    def _candidate_with_blob(self, marker: str = "a") -> tuple[dict, dict]:
        blob = create_candidate_blob(
            self.db_path,
            sha256=_digest(marker),
            stored_relpath=f"candidate-blobs/{marker}.png",
            mimetype="image/png",
            size_bytes=123,
            width=40,
            height=50,
        )
        candidate = create_candidate_item(self.db_path, content_hash=_digest(marker))
        add_candidate_asset(
            self.db_path,
            candidate_id=candidate["id"],
            blob_sha256=blob["sha256"],
            original_name=f"{marker}.png",
        )
        return candidate, blob

    def test_migration_is_additive_and_candidate_has_no_product_identity_fields(self) -> None:
        product, _created = upsert_product(
            self.db_path,
            keycode="KEEP-001",
            name_zh="原产品",
            lifecycle_status="shipped",
        )
        add_asset(
            self.db_path,
            product_id=int(product["id"]),
            asset_type="image",
            original_name="keep.png",
            stored_relpath="keep.png",
            sha256=_digest("1"),
        )
        before_product_schema = self._schema("products")
        before_asset_schema = self._schema("product_assets")
        before_products = self._rows("products")
        before_assets = self._rows("product_assets")

        ensure_candidate_store(self.db_path)
        ensure_candidate_store(self.db_path)

        self.assertEqual(self._schema("products"), before_product_schema)
        self.assertEqual(self._schema("product_assets"), before_asset_schema)
        self.assertEqual(self._rows("products"), before_products)
        self.assertEqual(self._rows("product_assets"), before_assets)
        candidate_columns = {str(row[1]) for row in self._schema("candidate_items")}
        self.assertTrue({"id", "content_hash", "category_id", "status"} <= candidate_columns)
        self.assertFalse(
            {"keycode", "name", "name_zh", "name_en", "lifecycle_status", "public_token"}
            & candidate_columns
        )
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_candidate_only_migration_adds_category_provenance_to_legacy_pool(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            legacy_db = Path(temp) / "legacy-product-library.db"
            ensure_store(legacy_db)
            candidate_id = str(uuid.uuid4())
            with closing(sqlite3.connect(legacy_db)) as connection:
                connection.execute(
                    """
                    CREATE TABLE candidate_items (
                        id TEXT PRIMARY KEY,
                        content_hash TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        category_id INTEGER REFERENCES product_categories(id) ON DELETE SET NULL,
                        category_source TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'active',
                        created_by_user_id INTEGER,
                        updated_by_user_id INTEGER,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        promoted_at REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO candidate_items (
                        id, content_hash, category_source, status, created_at, updated_at
                    ) VALUES (?, ?, '', 'active', 1, 1)
                    """,
                    (candidate_id, _digest("9")),
                )
                connection.commit()

            ensure_candidate_store(legacy_db)
            migrated = get_candidate_item(legacy_db, candidate_id)
            with closing(sqlite3.connect(legacy_db)) as connection:
                columns = {
                    str(row[1]) for row in connection.execute("PRAGMA table_info(candidate_items)")
                }

            self.assertIn("category_confidence", columns)
            self.assertIn("category_evidence_json", columns)
            self.assertIsNone(migrated["category_confidence"])
            self.assertEqual(migrated["category_evidence"], [])
            self.assertEqual(migrated["grouping_kind"], "single")

    def test_legacy_notnull_tag_confidence_migrates_without_losing_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            legacy_db = Path(temp) / "legacy-tag-confidence.db"
            ensure_store(legacy_db)
            candidate_id = str(uuid.uuid4())
            with closing(sqlite3.connect(legacy_db)) as connection:
                connection.execute(
                    """
                    CREATE TABLE candidate_items (
                        id TEXT PRIMARY KEY,
                        content_hash TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        category_id INTEGER REFERENCES product_categories(id) ON DELETE SET NULL,
                        category_source TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'active',
                        created_by_user_id INTEGER,
                        updated_by_user_id INTEGER,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        promoted_at REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO candidate_items (
                        id, content_hash, category_source, status, created_at, updated_at
                    ) VALUES (?, ?, '', 'active', 1, 1)
                    """,
                    (candidate_id, _digest("f")),
                )
                connection.execute(
                    """
                    CREATE TABLE candidate_tags (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                        tag_type TEXT NOT NULL,
                        tag_value TEXT NOT NULL,
                        normalized_value TEXT NOT NULL,
                        source TEXT NOT NULL,
                        confidence REAL NOT NULL DEFAULT 1,
                        evidence_json TEXT NOT NULL DEFAULT '[]',
                        decision TEXT NOT NULL DEFAULT 'accepted',
                        is_locked INTEGER NOT NULL DEFAULT 0,
                        created_by_user_id INTEGER,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        UNIQUE(candidate_id, tag_type, normalized_value, source)
                    )
                    """
                )
                cursor = connection.execute(
                    """
                    INSERT INTO candidate_tags (
                        candidate_id, tag_type, tag_value, normalized_value, source,
                        confidence, evidence_json, decision, is_locked, created_at, updated_at
                    ) VALUES (?, 'style', 'Natural', 'natural', 'ai', .75,
                              '["legacy"]', 'accepted', 0, 1, 1)
                    """,
                    (candidate_id,),
                )
                connection.execute(
                    """
                    CREATE TABLE candidate_tag_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tag_id INTEGER NOT NULL REFERENCES candidate_tags(id) ON DELETE RESTRICT,
                        candidate_id TEXT NOT NULL REFERENCES candidate_items(id) ON DELETE CASCADE,
                        old_snapshot_json TEXT NOT NULL,
                        new_snapshot_json TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        revised_by_user_id INTEGER,
                        created_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO candidate_tag_history (
                        tag_id, candidate_id, old_snapshot_json, new_snapshot_json, created_at
                    ) VALUES (?, ?, '{}', '{}', 1)
                    """,
                    (int(cursor.lastrowid), candidate_id),
                )
                connection.commit()

            ensure_candidate_store(legacy_db)
            tags = list_candidate_tags(legacy_db, candidate_id=candidate_id)
            history = list_manual_candidate_tag_history(
                legacy_db, candidate_id=candidate_id
            )
            with closing(sqlite3.connect(legacy_db)) as connection:
                confidence_column = next(
                    row
                    for row in connection.execute("PRAGMA table_info(candidate_tags)")
                    if row[1] == "confidence"
                )
                integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
                foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()

            self.assertEqual(tags[0]["confidence"], 0.75)
            self.assertEqual(len(history), 1)
            self.assertEqual(confidence_column[3], 0)
            self.assertEqual(integrity, "ok")
            self.assertEqual(foreign_keys, [])

    def test_image_first_candidate_crud_is_content_idempotent(self) -> None:
        candidate, blob = self._candidate_with_blob("a")
        reused_candidate = create_candidate_item(
            self.db_path,
            candidate_id=str(uuid.uuid4()),
            content_hash=_digest("a"),
        )
        reused_blob = create_candidate_blob(
            self.db_path,
            sha256=_digest("a"),
            stored_relpath="candidate-blobs/a.png",
            mimetype="image/png",
            size_bytes=123,
            width=40,
            height=50,
        )
        source = add_candidate_source(
            self.db_path,
            candidate_id=candidate["id"],
            source_type="folder",
            source_ref="王文昭/杯子/a.png",
            original_name="a.png",
            metadata={"owner": "王文昭"},
        )
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="style",
            tag_value="Natural",
            source="import",
            confidence=0.8,
            evidence=["folder"],
        )

        detail = get_candidate_item(self.db_path, candidate["id"])
        listed = list_candidate_items(self.db_path, query="natural")
        stats = candidate_stats(self.db_path)

        self.assertEqual(reused_candidate["id"], candidate["id"])
        self.assertTrue(reused_candidate["reused"])
        self.assertTrue(reused_blob["reused"])
        self.assertEqual(blob["sha256"], detail["assets"][0]["blob_sha256"])
        self.assertEqual(source["metadata"], {"owner": "王文昭"})
        self.assertEqual([item["id"] for item in listed], [candidate["id"]])
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["with_asset_total"], 1)
        for forbidden in ("keycode", "name", "name_zh", "lifecycle_status", "public_token"):
            self.assertNotIn(forbidden, detail)

    def test_manual_tag_accept_and_reject_override_automated_tags(self) -> None:
        candidate, _blob = self._candidate_with_blob("b")
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="color",
            tag_value="Green",
            source="ai",
            confidence=0.7,
        )
        rejected = add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="color",
            tag_value="green",
            source="manual",
            decision="rejected",
            created_by_user_id=7,
        )
        ignored = add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="color",
            tag_value="GREEN",
            source="ai",
            confidence=0.99,
        )
        accepted = add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="material",
            tag_value="Stainless Steel",
            source="manual",
        )
        protected = add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="material",
            tag_value="stainless steel",
            source="import",
        )

        effective = list_candidate_tags(self.db_path, candidate_id=candidate["id"])
        audit = list_candidate_tags(
            self.db_path,
            candidate_id=candidate["id"],
            include_suppressed=True,
            include_rejected=True,
        )

        self.assertTrue(rejected["is_locked"])
        self.assertTrue(ignored["protected"])
        self.assertEqual(ignored["decision"], "rejected")
        self.assertTrue(protected["protected"])
        self.assertEqual(protected["id"], accepted["id"])
        self.assertEqual([(tag["tag_type"], tag["tag_value"]) for tag in effective], [
            ("material", "Stainless Steel")
        ])
        self.assertEqual(len(audit), 3)
        self.assertEqual(list_candidate_items(self.db_path, query="green"), [])
        self.assertEqual(
            [item["id"] for item in list_candidate_items(self.db_path, query="stainless")],
            [candidate["id"]],
        )

    def test_manual_category_is_not_overwritten_by_ai(self) -> None:
        first = create_category(self.db_path, name="杯子")
        second = create_category(self.db_path, name="饭盒")
        candidate, _blob = self._candidate_with_blob("c")
        manual = set_candidate_category(
            self.db_path,
            candidate["id"],
            category_id=int(first["id"]),
            source="manual",
            confidence=1.0,
            evidence=["人工确认"],
        )
        attempted = set_candidate_category(
            self.db_path,
            candidate["id"],
            category_id=int(second["id"]),
            source="ai",
            confidence=0.99,
            evidence=[{"model": "vision-v1"}],
        )

        self.assertEqual(manual["category_source"], "manual")
        self.assertEqual(manual["category_confidence"], 1.0)
        self.assertEqual(manual["category_evidence"], ["人工确认"])
        self.assertTrue(attempted["protected"])
        self.assertEqual(attempted["category_id"], int(first["id"]))
        self.assertEqual(attempted["category_evidence"], ["人工确认"])

    def test_ai_category_provenance_is_preserved_and_part_of_import_idempotency(self) -> None:
        category = create_category(self.db_path, name="午餐包")
        batch = create_candidate_import_batch(
            self.db_path,
            idempotency_key="ai-category",
            manifest_hash=_digest("8"),
        )
        payload = dict(
            import_batch_id=batch["id"],
            source_item_id="ai-category-item",
            content_hash=_digest("8"),
            blobs=[{
                "sha256": _digest("8"),
                "stored_relpath": "candidate-blobs/8.png",
            }],
            category_id=int(category["id"]),
            category_source="ai",
            category_confidence=0.86,
            category_evidence=[{"model": "vision-v1", "region": "full-image"}],
        )
        imported = create_candidate_for_import(self.db_path, **payload)
        detail = get_candidate_item(self.db_path, imported["candidate"]["id"])
        listed = list_candidate_items(self.db_path)

        self.assertEqual(detail["category_source"], "ai")
        self.assertEqual(detail["category_confidence"], 0.86)
        self.assertEqual(
            detail["category_evidence"],
            [{"model": "vision-v1", "region": "full-image"}],
        )
        self.assertEqual(listed[0]["category_evidence"], detail["category_evidence"])
        self.assertTrue(create_candidate_for_import(self.db_path, **payload)["import_item_reused"])
        with self.assertRaises(CandidateConflictError):
            create_candidate_for_import(
                self.db_path,
                **{**payload, "category_source": "import"},
            )
        with self.assertRaises(ValueError):
            create_candidate_for_import(
                self.db_path,
                **{**payload, "category_source": "manual"},
            )

    def test_index_claim_save_fts_and_failure_are_candidate_scoped(self) -> None:
        first, _blob = self._candidate_with_blob("d")
        add_candidate_tag(
            self.db_path,
            candidate_id=first["id"],
            tag_type="type",
            tag_value="杯子",
            source="manual",
        )
        second, _blob2 = self._candidate_with_blob("e")

        claimed = claim_candidate_for_index(self.db_path)
        self.assertEqual(claimed["id"], first["id"])
        self.assertEqual(len(claimed["assets"]), 1)
        saved = save_candidate_profile(
            self.db_path,
            candidate_id=first["id"],
            source_hash=_digest("f"),
            structured={"type": "杯子", "style": ["natural"]},
            search_text="绿色 natural 户外 杯子",
            embedding=[0.1, 0.2, 0.3],
            image_count=1,
            model_version="vision-v1",
            prompt_version="candidate-v1",
            claim_token=claimed["claim_token"],
            claim_source_hash=claimed["claim_source_hash"],
        )
        next_claim = claim_candidate_for_index(self.db_path)
        failed = mark_candidate_index_failed(
            self.db_path,
            second["id"],
            "bad image",
            claim_token=next_claim["claim_token"],
            claim_source_hash=next_claim["claim_source_hash"],
        )
        hits = search_candidate_fts(self.db_path, ["杯子"])

        self.assertEqual(saved["index_status"], "ready")
        self.assertEqual(next_claim["id"], second["id"])
        self.assertEqual(failed["index_status"], "failed")
        self.assertIn(first["id"], hits)
        self.assertNotIn(second["id"], hits)

    def test_content_reuse_rejects_grouping_asset_role_and_order_conflicts(self) -> None:
        first_batch = create_candidate_import_batch(
            self.db_path, idempotency_key="strict-1", manifest_hash=_digest("1")
        )
        blobs = [
            {
                "sha256": _digest("a"),
                "stored_relpath": "candidate-blobs/a.png",
                "asset_role": "front",
                "sort_order": 0,
            },
            {
                "sha256": _digest("b"),
                "stored_relpath": "candidate-blobs/b.png",
                "asset_role": "back",
                "sort_order": 1,
            },
        ]
        first = create_candidate_for_import(
            self.db_path,
            import_batch_id=first_batch["id"],
            source_item_id="strict-item",
            content_hash=_digest("c"),
            blobs=blobs,
            grouping_kind="same_product_multiview",
        )
        self.assertEqual(
            first["candidate"]["grouping_kind"], "same_product_multiview"
        )

        grouping_batch = create_candidate_import_batch(
            self.db_path, idempotency_key="strict-2", manifest_hash=_digest("2")
        )
        with self.assertRaises(CandidateConflictError):
            create_candidate_for_import(
                self.db_path,
                import_batch_id=grouping_batch["id"],
                source_item_id="strict-item-2",
                content_hash=_digest("c"),
                blobs=blobs,
                grouping_kind="variant_family",
            )

        order_batch = create_candidate_import_batch(
            self.db_path, idempotency_key="strict-3", manifest_hash=_digest("3")
        )
        with self.assertRaises(CandidateConflictError):
            create_candidate_for_import(
                self.db_path,
                import_batch_id=order_batch["id"],
                source_item_id="strict-item-3",
                content_hash=_digest("c"),
                blobs=[blobs[1], blobs[0]],
                grouping_kind="same_product_multiview",
            )

        role_batch = create_candidate_import_batch(
            self.db_path, idempotency_key="strict-4", manifest_hash=_digest("4")
        )
        changed_role = [dict(blobs[0]), dict(blobs[1])]
        changed_role[0]["asset_role"] = "detail"
        with self.assertRaises(CandidateConflictError):
            create_candidate_for_import(
                self.db_path,
                import_batch_id=role_batch["id"],
                source_item_id="strict-item-4",
                content_hash=_digest("c"),
                blobs=changed_role,
                grouping_kind="same_product_multiview",
            )

    def test_reused_asset_source_and_tag_metadata_must_match(self) -> None:
        candidate, blob = self._candidate_with_blob("a")
        with self.assertRaises(CandidateConflictError):
            add_candidate_asset(
                self.db_path,
                candidate_id=candidate["id"],
                blob_sha256=blob["sha256"],
                asset_role="detail",
                sort_order=0,
            )
        add_candidate_source(
            self.db_path,
            candidate_id=candidate["id"],
            source_type="folder",
            source_ref="same/path",
            original_name="a.png",
            metadata={"owner": "A"},
        )
        with self.assertRaises(CandidateConflictError):
            add_candidate_source(
                self.db_path,
                candidate_id=candidate["id"],
                source_type="folder",
                source_ref="same/path",
                original_name="a.png",
                metadata={"owner": "B"},
            )
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="style",
            tag_value="Natural",
            source="ai",
            confidence=0.8,
            evidence=["vision-v1"],
        )
        with self.assertRaises(CandidateConflictError):
            add_candidate_tag(
                self.db_path,
                candidate_id=candidate["id"],
                tag_type="style",
                tag_value="Natural",
                source="ai",
                confidence=0.9,
                evidence=["vision-v2"],
            )

    def test_stale_index_worker_cannot_overwrite_new_candidate_state(self) -> None:
        candidate, _blob = self._candidate_with_blob("b")
        claimed = claim_candidate_for_index(self.db_path)
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="style",
            tag_value="new-state",
            source="manual",
        )
        stale = save_candidate_profile(
            self.db_path,
            candidate_id=candidate["id"],
            source_hash=_digest("c"),
            structured={"style": "old-state"},
            search_text="old-state",
            embedding=[0.1],
            image_count=1,
            model_version="vision-v1",
            prompt_version="candidate-v1",
            claim_token=claimed["claim_token"],
            claim_source_hash=claimed["claim_source_hash"],
        )
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["index_status"], "pending")
        self.assertEqual(search_candidate_fts(self.db_path, ["old-state"]), {})

        fresh_claim = claim_candidate_for_index(self.db_path)
        wrong_owner = save_candidate_profile(
            self.db_path,
            candidate_id=candidate["id"],
            source_hash=_digest("d"),
            structured={"style": "stale-owner"},
            search_text="stale-owner",
            embedding=[0.15],
            image_count=1,
            model_version="vision-v1",
            prompt_version="candidate-v1",
            claim_token=claimed["claim_token"],
            claim_source_hash=claimed["claim_source_hash"],
        )
        self.assertTrue(wrong_owner["stale"])
        self.assertEqual(wrong_owner["index_status"], "processing")
        saved = save_candidate_profile(
            self.db_path,
            candidate_id=candidate["id"],
            source_hash=_digest("d"),
            structured={"style": "new-state"},
            search_text="new-state",
            embedding=[0.2],
            image_count=1,
            model_version="vision-v1",
            prompt_version="candidate-v1",
            claim_token=fresh_claim["claim_token"],
            claim_source_hash=fresh_claim["claim_source_hash"],
        )
        self.assertFalse(saved["stale"])
        self.assertEqual(saved["index_status"], "ready")
        self.assertIn(candidate["id"], search_candidate_fts(self.db_path, ["new-state"]))

    def test_import_tag_unknown_confidence_stays_null(self) -> None:
        batch = create_candidate_import_batch(
            self.db_path, idempotency_key="null-tag", manifest_hash=_digest("e")
        )
        imported = create_candidate_for_import(
            self.db_path,
            import_batch_id=batch["id"],
            source_item_id="null-tag-item",
            content_hash=_digest("e"),
            blobs=[{
                "sha256": _digest("e"),
                "stored_relpath": "candidate-blobs/e.png",
            }],
            tags=[{
                "tag_type": "style",
                "tag_value": "unknown-confidence",
                "source": "ai",
                "confidence": None,
                "evidence": ["visual-model-high"],
            }],
        )
        detail = get_candidate_item(self.db_path, imported["candidate"]["id"])
        self.assertIsNone(detail["all_tags"][0]["confidence"])
        with closing(sqlite3.connect(self.db_path)) as connection:
            stored = connection.execute(
                "SELECT confidence FROM candidate_tags"
            ).fetchone()[0]
            notnull = next(
                row[3]
                for row in connection.execute("PRAGMA table_info(candidate_tags)")
                if row[1] == "confidence"
            )
        self.assertIsNone(stored)
        self.assertEqual(notnull, 0)

    def test_manual_tag_revision_is_explicit_locked_and_audited(self) -> None:
        candidate, _blob = self._candidate_with_blob("c")
        manual = add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="color",
            tag_value="Green",
            source="manual",
            confidence=0.7,
            evidence=["curator"],
            decision="accepted",
        )
        with self.assertRaises(CandidateProtectedError):
            add_candidate_tag(
                self.db_path,
                candidate_id=candidate["id"],
                tag_type="color",
                tag_value="Green",
                source="manual",
                confidence=0.8,
                evidence=["revision"],
                decision="rejected",
            )
        revised = revise_manual_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="color",
            tag_value="green",
            decision="rejected",
            confidence=0.8,
            evidence=["revision"],
            reason="人工复核",
            user_id=9,
        )
        protected = add_candidate_tag(
            self.db_path,
            candidate_id=candidate["id"],
            tag_type="color",
            tag_value="GREEN",
            source="ai",
            confidence=1,
        )
        history = list_manual_candidate_tag_history(
            self.db_path, candidate_id=candidate["id"], tag_id=int(manual["id"])
        )

        self.assertTrue(revised["is_locked"])
        self.assertEqual(revised["decision"], "rejected")
        self.assertTrue(protected["protected"])
        self.assertEqual(protected["decision"], "rejected")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["old_snapshot"]["decision"], "accepted")
        self.assertEqual(history[0]["new_snapshot"]["decision"], "rejected")
        self.assertEqual(history[0]["reason"], "人工复核")

    def test_completed_replay_validates_every_target_and_audit_inventory(self) -> None:
        target_cases = [
            ("candidate_items", "candidate"),
            ("candidate_blobs", "blob"),
            ("candidate_item_assets", "asset"),
            ("candidate_sources", "source"),
            ("candidate_tags", "tag"),
            ("candidate_import_items", "audit"),
        ]
        for index, (table, kind) in enumerate(target_cases, start=1):
            marker = str(index)
            batch = create_candidate_import_batch(
                self.db_path,
                idempotency_key=f"validate-{marker}",
                manifest_hash=_digest(marker),
            )
            imported = create_candidate_for_import(
                self.db_path,
                import_batch_id=batch["id"],
                source_item_id=f"validate-item-{marker}",
                content_hash=_digest(marker),
                blobs=[{
                    "sha256": _digest(marker),
                    "stored_relpath": f"candidate-blobs/{marker}.png",
                }],
                sources=[{
                    "source_type": "folder",
                    "source_ref": f"source/{marker}.png",
                }],
                tags=[{
                    "tag_type": "type",
                    "tag_value": f"type-{marker}",
                    "source": "import",
                }],
            )
            update_candidate_import_batch(
                self.db_path, batch["id"], status="completed", summary={}
            )
            self.assertTrue(
                validate_candidate_import_batch(self.db_path, batch["id"])["valid"]
            )
            candidate_id = imported["candidate"]["id"]
            with closing(sqlite3.connect(self.db_path)) as connection:
                if kind == "candidate":
                    connection.execute("DELETE FROM candidate_items WHERE id = ?", (candidate_id,))
                elif kind == "blob":
                    connection.execute(
                        "DELETE FROM candidate_blobs WHERE sha256 = ?", (_digest(marker),)
                    )
                elif kind == "asset":
                    connection.execute(
                        "DELETE FROM candidate_item_assets WHERE candidate_id = ?",
                        (candidate_id,),
                    )
                elif kind == "source":
                    connection.execute(
                        "DELETE FROM candidate_sources WHERE candidate_id = ?", (candidate_id,)
                    )
                elif kind == "tag":
                    connection.execute(
                        "DELETE FROM candidate_tags WHERE candidate_id = ?", (candidate_id,)
                    )
                else:
                    connection.execute(
                        """
                        DELETE FROM candidate_import_items
                        WHERE import_batch_id = ? AND item_kind = 'source'
                        """,
                        (batch["id"],),
                    )
                connection.commit()
            with self.subTest(target=table):
                with self.assertRaises(CandidateConflictError):
                    validate_candidate_import_batch(self.db_path, batch["id"])

    def test_link_marks_candidate_promoted_without_mutating_product(self) -> None:
        product, _created = upsert_product(
            self.db_path,
            keycode="NEW-001",
            name_zh="新建正式产品",
            lifecycle_status="sampling",
        )
        before = get_product(self.db_path, int(product["id"]))
        candidate, _blob = self._candidate_with_blob("f")

        link = link_candidate_to_product(
            self.db_path,
            candidate_id=candidate["id"],
            product_id=int(product["id"]),
            created_by_user_id=8,
        )
        repeated = link_candidate_to_product(
            self.db_path,
            candidate_id=candidate["id"],
            product_id=int(product["id"]),
        )

        self.assertFalse(link["reused"])
        self.assertTrue(repeated["reused"])
        self.assertEqual(get_candidate_item(self.db_path, candidate["id"])["status"], "promoted")
        self.assertEqual(get_product(self.db_path, int(product["id"])), before)

    def test_link_rejects_archived_second_product_and_other_types(self) -> None:
        candidate, _blob = self._candidate_with_blob("d")
        first_product, _created = upsert_product(
            self.db_path,
            keycode="LINK-FIRST-001",
            name_zh="首次关联产品",
            lifecycle_status="sampling",
        )
        second_product, _created = upsert_product(
            self.db_path,
            keycode="LINK-SECOND-001",
            name_zh="第二关联产品",
            lifecycle_status="sampling",
        )

        set_candidate_status(self.db_path, candidate["id"], status="archived")
        with self.assertRaisesRegex(CandidateProtectedError, "可匹配状态"):
            link_candidate_to_product(
                self.db_path,
                candidate_id=candidate["id"],
                product_id=int(first_product["id"]),
            )
        set_candidate_status(self.db_path, candidate["id"], status="active")
        with self.assertRaisesRegex(CandidateProtectedError, "只允许"):
            link_candidate_to_product(
                self.db_path,
                candidate_id=candidate["id"],
                product_id=int(first_product["id"]),
                link_type="reference",
            )

        link_candidate_to_product(
            self.db_path,
            candidate_id=candidate["id"],
            product_id=int(first_product["id"]),
        )
        with self.assertRaisesRegex(CandidateProtectedError, "可匹配状态"):
            link_candidate_to_product(
                self.db_path,
                candidate_id=candidate["id"],
                product_id=int(second_product["id"]),
            )
        refreshed = get_candidate_item(self.db_path, candidate["id"])
        self.assertEqual(refreshed["status"], "promoted")
        self.assertEqual(len(refreshed["product_links"]), 1)
        self.assertEqual(
            int(refreshed["product_links"][0]["product_id"]),
            int(first_product["id"]),
        )

    def test_status_machine_protects_promoted_and_linked_candidates(self) -> None:
        candidate, _blob = self._candidate_with_blob("e")
        archived = set_candidate_status(
            self.db_path,
            candidate["id"],
            status="archived",
            user_id=5,
        )
        self.assertEqual(archived["status"], "archived")
        restored = set_candidate_status(
            self.db_path,
            candidate["id"],
            status="active",
            user_id=5,
        )
        self.assertEqual(restored["status"], "active")
        with self.assertRaisesRegex(CandidateProtectedError, "正式产品创建流程"):
            set_candidate_status(self.db_path, candidate["id"], status="promoted")

        product, _created = upsert_product(
            self.db_path,
            keycode="STATUS-LOCK-001",
            name_zh="状态锁定产品",
            lifecycle_status="sampling",
        )
        link_candidate_to_product(
            self.db_path,
            candidate_id=candidate["id"],
            product_id=int(product["id"]),
            created_by_user_id=5,
        )
        for requested_status in ("archived", "active"):
            with self.subTest(promoted_to=requested_status):
                with self.assertRaisesRegex(CandidateProtectedError, "不能归档或恢复"):
                    set_candidate_status(
                        self.db_path,
                        candidate["id"],
                        status=requested_status,
                    )
                self.assertEqual(
                    get_candidate_item(self.db_path, candidate["id"])["status"],
                    "promoted",
                )

        for legacy_status, requested_status in (
            ("active", "archived"),
            ("archived", "active"),
        ):
            with self.subTest(linked_legacy_status=legacy_status):
                with closing(sqlite3.connect(self.db_path)) as connection, connection:
                    connection.execute(
                        "UPDATE candidate_items SET status = ? WHERE id = ?",
                        (legacy_status, candidate["id"]),
                    )
                with self.assertRaisesRegex(CandidateProtectedError, "已关联正式产品"):
                    set_candidate_status(
                        self.db_path,
                        candidate["id"],
                        status=requested_status,
                    )
                self.assertEqual(
                    get_candidate_item(self.db_path, candidate["id"])["status"],
                    legacy_status,
                )

    def test_atomic_import_is_idempotent_and_clean_rollback_returns_blob_path(self) -> None:
        manifest_hash = _digest("2")
        batch = create_candidate_import_batch(
            self.db_path,
            idempotency_key="manifest-2",
            manifest_hash=manifest_hash,
            source_name="资料库整理",
        )
        payload = dict(
            import_batch_id=batch["id"],
            source_item_id="王文昭/杯子/001",
            content_hash=_digest("3"),
            blobs=[{
                "sha256": _digest("3"),
                "stored_relpath": "candidate-blobs/3.png",
                "mimetype": "image/png",
                "size_bytes": 100,
                "original_name": "3.png",
            }],
            sources=[{
                "source_type": "folder",
                "source_ref": "王文昭/杯子/001.png",
                "original_name": "001.png",
            }],
            tags=[{
                "tag_type": "type",
                "tag_value": "杯子",
                "source": "import",
                "confidence": 1,
            }],
        )
        imported = create_candidate_for_import(self.db_path, **payload)
        repeated = create_candidate_for_import(self.db_path, **payload)
        update_candidate_import_batch(
            self.db_path,
            batch["id"],
            status="completed",
            summary={"candidate_total": 1},
        )
        rolled_back = rollback_candidate_import_batch(self.db_path, batch["id"])
        repeated_rollback = rollback_candidate_import_batch(self.db_path, batch["id"])

        self.assertEqual(imported["created"]["candidate"], 1)
        self.assertTrue(repeated["import_item_reused"])
        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertEqual(rolled_back["deleted_candidates"], 1)
        self.assertEqual(rolled_back["deleted_blobs"], 1)
        self.assertEqual(rolled_back["cleanup_relpaths"], ["candidate-blobs/3.png"])
        self.assertIsNone(get_candidate_item(self.db_path, imported["candidate"]["id"]))
        self.assertTrue(repeated_rollback["reused"])
        self.assertEqual(
            get_candidate_import_batch_by_manifest(self.db_path, manifest_hash)["status"],
            "rolled_back",
        )

    def test_changed_candidate_causes_conservative_partial_rollback(self) -> None:
        batch = create_candidate_import_batch(
            self.db_path,
            idempotency_key="manifest-4",
            manifest_hash=_digest("4"),
        )
        imported = create_candidate_for_import(
            self.db_path,
            import_batch_id=batch["id"],
            source_item_id="item-4",
            content_hash=_digest("4"),
            blobs=[{
                "sha256": _digest("4"),
                "stored_relpath": "candidate-blobs/4.png",
            }],
        )
        candidate_id = imported["candidate"]["id"]
        add_candidate_tag(
            self.db_path,
            candidate_id=candidate_id,
            tag_type="style",
            tag_value="人工保留",
            source="manual",
        )
        update_candidate_import_batch(self.db_path, batch["id"], status="completed")

        result = rollback_candidate_import_batch(self.db_path, batch["id"])

        self.assertEqual(result["status"], "rollback_partial")
        self.assertEqual(result["blocked_candidates"], [candidate_id])
        self.assertEqual(result["cleanup_relpaths"], [])
        self.assertIsNotNone(get_candidate_item(self.db_path, candidate_id))
        with self.assertRaises(CandidateConflictError):
            restart_candidate_import_batch(self.db_path, batch["id"])

    def test_failed_full_rollback_can_be_restarted_and_retried(self) -> None:
        batch = create_candidate_import_batch(
            self.db_path,
            idempotency_key="retry-manifest",
            manifest_hash=_digest("7"),
        )
        payload = dict(
            import_batch_id=batch["id"],
            source_item_id="retry-item",
            content_hash=_digest("7"),
            blobs=[{
                "sha256": _digest("7"),
                "stored_relpath": "candidate-blobs/7.png",
            }],
            tags=[{"tag_type": "type", "tag_value": "杯子", "source": "import"}],
        )
        first = create_candidate_for_import(self.db_path, **payload)
        update_candidate_import_batch(
            self.db_path, batch["id"], status="failed", error_message="simulated"
        )
        rolled_back = rollback_candidate_import_batch(self.db_path, batch["id"])
        reopened = create_candidate_import_batch(
            self.db_path,
            idempotency_key="another-key",
            manifest_hash=_digest("7"),
        )
        restarted = restart_candidate_import_batch(
            self.db_path, reopened["id"], summary={"retry": 1}
        )
        second = create_candidate_for_import(self.db_path, **payload)
        completed = update_candidate_import_batch(
            self.db_path, batch["id"], status="completed", summary={"candidate_total": 1}
        )

        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertEqual(reopened["id"], batch["id"])
        self.assertEqual(reopened["status"], "rolled_back")
        self.assertEqual(restarted["status"], "started")
        self.assertGreater(restarted["archived_item_count"], 0)
        self.assertNotEqual(first["candidate"]["id"], second["candidate"]["id"])
        self.assertEqual(completed["status"], "completed")

    def test_batch_idempotency_key_rejects_different_manifest(self) -> None:
        first = create_candidate_import_batch(
            self.db_path,
            idempotency_key="same-key",
            manifest_hash=_digest("5"),
            source_name="folder",
        )
        repeated = create_candidate_import_batch(
            self.db_path,
            idempotency_key="same-key",
            manifest_hash=_digest("5"),
            source_name="folder",
        )
        self.assertEqual(first["id"], repeated["id"])
        self.assertTrue(repeated["reused"])
        reused_by_manifest = create_candidate_import_batch(
            self.db_path,
            idempotency_key="different-key-same-content",
            manifest_hash=_digest("5"),
            source_name="renamed-folder",
        )
        self.assertEqual(first["id"], reused_by_manifest["id"])
        self.assertTrue(reused_by_manifest["reused_by_manifest"])
        with self.assertRaises(CandidateConflictError):
            create_candidate_import_batch(
                self.db_path,
                idempotency_key="same-key",
                manifest_hash=_digest("6"),
                source_name="folder",
            )


if __name__ == "__main__":
    unittest.main()
