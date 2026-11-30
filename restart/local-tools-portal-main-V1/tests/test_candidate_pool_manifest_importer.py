from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

from PIL import Image

from portal_tools.product_library import candidate_manifest_importer
from portal_tools.product_library.candidate_manifest_importer import (
    ManifestImportError,
    compute_candidate_manifest_id,
    import_candidate_manifest,
    preflight_candidate_manifest,
)
from portal_tools.product_library.candidate_store import (
    create_candidate_import_batch,
    ensure_candidate_store,
    get_candidate_import_batch_by_manifest,
    update_candidate_import_batch,
)
from product_library_store import create_category, ensure_store, list_products, upsert_product


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (3, 2), color).save(output, format="PNG")
    return output.getvalue()


RED_PNG = _png_bytes((255, 0, 0))
BLUE_PNG = _png_bytes((0, 0, 255))
GREEN_PNG = _png_bytes((0, 255, 0))


class CandidatePoolManifestImporterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.source_root = self.root / "source"
        self.source_root.mkdir()
        self.asset_root = self.root / "assets"
        self.db_path = self.root / "product_library.db"
        ensure_store(self.db_path)
        self.category = create_category(
            self.db_path, name="午餐包", aliases=["lunch bag"]
        )
        (self.source_root / "images").mkdir()
        (self.source_root / "images" / "red.png").write_bytes(RED_PNG)
        (self.source_root / "images" / "blue.png").write_bytes(BLUE_PNG)
        (self.source_root / "images" / "green.png").write_bytes(GREEN_PNG)

    @staticmethod
    def _finish(payload: dict[str, object]) -> dict[str, object]:
        result = json.loads(json.dumps(payload, ensure_ascii=False))
        result["manifest_id"] = compute_candidate_manifest_id(result)
        return result

    @staticmethod
    def _asset(
        source_item_id: str,
        path: str,
        content: bytes,
        **extra: object,
    ) -> dict[str, object]:
        return {
            "source_item_id": source_item_id,
            "asset_type": "image",
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "source": {"kind": "loose", "path": path},
            **extra,
        }

    def _item(
        self,
        source_item_id: str = "candidate-001",
        *,
        assets: list[dict[str, object]] | None = None,
        grouping_kind: str = "single",
    ) -> dict[str, object]:
        def provenance(value: str, field: str) -> dict[str, object]:
            return {
                "value": value,
                "source": "import",
                "confidence": None,
                "evidence": [f"test-fixture:{field}"],
            }

        return {
            "source_item_id": source_item_id,
            "category": provenance("lunch bag", "category"),
            "grouping_kind": grouping_kind,
            "tags": {
                "type": [provenance("保温午餐包", "type")],
                "style": [provenance("简约", "style")],
                "color": [provenance("红色", "color")],
            },
            "assets": assets
            if assets is not None
            else [self._asset("asset-red", "images/red.png", RED_PNG)],
        }

    def _manifest(self, items: list[dict[str, object]] | None = None) -> dict[str, object]:
        return self._finish(
            {
                "schema_version": 1,
                "items": items if items is not None else [self._item()],
            }
        )

    def _candidate_counts(self) -> tuple[int, int, int, int, int]:
        ensure_candidate_store(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection:
            return tuple(
                int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in (
                    "candidate_items",
                    "candidate_blobs",
                    "candidate_item_assets",
                    "candidate_sources",
                    "candidate_tags",
                )
            )

    def test_preflight_is_read_only_and_has_no_product_identity(self) -> None:
        product, created = upsert_product(
            self.db_path, keycode="REAL-001", name_zh="正式产品"
        )
        self.assertTrue(created)
        before_db = self.db_path.read_bytes()
        report = preflight_candidate_manifest(
            self._manifest(),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )

        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["item_count"], 1)
        self.assertEqual(report["asset_count"], 1)
        self.assertEqual(report["unique_blob_count"], 1)
        self.assertEqual(report["tag_count"], 3)
        self.assertEqual(self.db_path.read_bytes(), before_db)
        self.assertFalse(self.asset_root.exists())
        products = list_products(self.db_path)
        self.assertEqual([(item["id"], item["keycode"]) for item in products], [(product["id"], "REAL-001")])

    def test_every_formal_product_field_is_rejected(self) -> None:
        for field, value in {
            "keycode": "FAKE-001",
            "name": "fake",
            "name_zh": "假名称",
            "name_en": "fake name",
            "stage": "candidate",
            "lifecycle_status": "candidate",
            "public_token": "secret",
            "public_fields": [],
            "barcode": "123",
            "price": "1.00",
            "material": "polyester",
        }.items():
            with self.subTest(field=field):
                item = self._item()
                item[field] = value
                with self.assertRaisesRegex(ManifestImportError, "正式产品字段"):
                    preflight_candidate_manifest(
                        self._manifest([item]),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                    )

    def test_schema_category_grouping_and_tags_are_fail_closed(self) -> None:
        cases: list[tuple[str, dict[str, object], str]] = []
        category_id = self._item()
        category_id["category_id"] = int(self.category["id"])
        cases.append(("category-id", category_id, "未允许字段"))
        string_category = self._item()
        string_category["category"] = "午餐包"
        cases.append(("string-category", string_category, "null 或含 value/source/confidence/evidence"))
        missing_tags = self._item()
        missing_tags.pop("tags")
        cases.append(("missing", missing_tags, "缺少必填字段"))
        bad_tags = self._item()
        bad_tags["tags"] = {"command": ["do something"]}
        cases.append(("tag-type", bad_tags, "未允许的标签类型"))
        duplicate_tags = self._item()
        duplicate_tags["tags"] = {
            "style": [
                {
                    "value": "Natural",
                    "source": "import",
                    "confidence": None,
                    "evidence": ["audit#1"],
                },
                {
                    "value": "natural",
                    "source": "import",
                    "confidence": None,
                    "evidence": ["audit#2"],
                },
            ]
        }
        cases.append(("tag-duplicate", duplicate_tags, "重复标签"))
        string_tag = self._item()
        string_tag["tags"] = {"style": ["Natural"]}
        cases.append(("string-tag", string_tag, "provenance 对象"))
        bad_single = self._item(
            assets=[
                self._asset("a-red", "images/red.png", RED_PNG),
                self._asset("a-blue", "images/blue.png", BLUE_PNG),
            ]
        )
        cases.append(("single", bad_single, "single 分组"))
        bad_multiview = self._item(grouping_kind="same_product_multiview")
        cases.append(("multiview", bad_multiview, "至少需要两张"))

        for label, item, message in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ManifestImportError, message):
                    preflight_candidate_manifest(
                        self._manifest([item]),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                    )

    def test_structured_ai_provenance_is_preserved_and_manual_is_rejected(self) -> None:
        item = self._item()
        item["category"] = {
            "value": "午餐包",
            "source": "ai",
            "confidence": 0.9,
            "evidence": ["agent_zde/candidate_groups.jsonl#group-001:category"],
        }
        item["tags"] = {
            "type": [
                {
                    "value": "保温午餐包",
                    "source": "ai",
                    "confidence": 0.86,
                    "evidence": [
                        "agent_xkj/candidate_groups.jsonl#group-001:suggested_category"
                    ],
                }
            ]
        }
        manifest = self._manifest([item])
        preflight = preflight_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(
            preflight["category_source_counts"],
            {"ai": 1, "import": 0, "unclassified": 0},
        )
        self.assertEqual(preflight["tag_source_counts"], {"ai": 1, "import": 0})
        self.assertRegex(preflight["category_provenance_sha256"], r"^[0-9a-f]{64}$")

        imported = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(imported["status"], "completed")
        with closing(sqlite3.connect(self.db_path)) as connection:
            category_row = connection.execute(
                """
                SELECT category_source, category_confidence, category_evidence_json
                FROM candidate_items
                """
            ).fetchone()
            tag = connection.execute(
                "SELECT source, confidence, evidence_json FROM candidate_tags"
            ).fetchone()
        self.assertEqual(category_row[0], "ai")
        self.assertAlmostEqual(float(category_row[1]), 0.9)
        self.assertEqual(
            json.loads(category_row[2]),
            ["agent_zde/candidate_groups.jsonl#group-001:category"],
        )
        self.assertEqual(tag[0], "ai")
        self.assertAlmostEqual(float(tag[1]), 0.86)
        self.assertEqual(
            json.loads(tag[2]),
            ["agent_xkj/candidate_groups.jsonl#group-001:suggested_category"],
        )

        missing_confidence = self._item(
            source_item_id="unknown-confidence",
            assets=[self._asset("asset-green", "images/green.png", GREEN_PNG)],
        )
        missing_confidence["category"] = {
            "value": "午餐包",
            "source": "ai",
            "evidence": ["audit#category-without-numeric-confidence"],
        }
        missing_confidence["tags"] = {
            "shape": [
                {
                    "value": "rectangular_soft_bag",
                    "source": "ai",
                    "evidence": ["audit#qualitative-high-not-converted"],
                }
            ]
        }
        unknown_report = preflight_candidate_manifest(
            self._manifest([missing_confidence]),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.root / "unknown-confidence-assets",
        )
        self.assertEqual(
            unknown_report["category_source_counts"],
            {"ai": 1, "import": 0, "unclassified": 0},
        )

        invalid_values = [
            {
                "value": "保温午餐包",
                "source": "manual",
                "confidence": 0.9,
                "evidence": ["audit"],
            },
            {
                "value": "保温午餐包",
                "source": "ai",
                "confidence": 1.1,
                "evidence": ["audit"],
            },
            {
                "value": "保温午餐包",
                "source": "ai",
                "confidence": 0.9,
                "evidence": [],
            },
            {
                "value": "保温午餐包",
                "source": "ai",
                "confidence": 0.9,
                "evidence": ["audit"],
                "decision": "accepted",
            },
            {
                "value": "保温午餐包",
                "source": "ai",
                "confidence": "high",
                "evidence": ["audit"],
            },
        ]
        for index, invalid in enumerate(invalid_values):
            with self.subTest(index=index):
                bad_item = self._item(source_item_id=f"bad-{index}")
                bad_item["tags"] = {"type": [invalid]}
                with self.assertRaises(ManifestImportError):
                    preflight_candidate_manifest(
                        self._manifest([bad_item]),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.root / f"bad-assets-{index}",
                    )

    def test_explicit_null_category_is_importable_and_keeps_no_category_provenance(self) -> None:
        item = self._item()
        item["category"] = None
        item["tags"] = {
            "type": [
                {
                    "value": "野餐垫",
                    "source": "import",
                    "confidence": None,
                    "evidence": ["workbook:Sheet1!A7"],
                }
            ]
        }
        manifest = self._manifest([item])
        report = preflight_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(
            report["category_source_counts"],
            {"ai": 0, "import": 0, "unclassified": 1},
        )
        self.assertEqual(report["tag_source_counts"], {"ai": 0, "import": 1})

        imported = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(imported["status"], "completed")
        with closing(sqlite3.connect(self.db_path)) as connection:
            row = connection.execute(
                "SELECT category_id, category_source, category_confidence, category_evidence_json FROM candidate_items"
            ).fetchone()
        self.assertEqual(row, (None, "", None, "[]"))

    def test_content_hash_is_the_order_independent_sha_set(self) -> None:
        assets = [
            self._asset("asset-red", "images/red.png", RED_PNG),
            self._asset("asset-blue", "images/blue.png", BLUE_PNG),
        ]
        first = preflight_candidate_manifest(
            self._manifest(
                [
                    self._item(
                        assets=assets,
                        grouping_kind="same_product_multiview",
                    )
                ]
            ),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        second_assets = [dict(assets[1]), dict(assets[0])]
        second = preflight_candidate_manifest(
            self._manifest(
                [
                    self._item(
                        assets=second_assets,
                        grouping_kind="same_product_multiview",
                    )
                ]
            ),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(first["content_hashes"], second["content_hashes"])

    def test_loose_source_path_symlink_hash_size_format_and_pixels_are_gated(self) -> None:
        cases: list[tuple[str, dict[str, object]]] = []
        cases.append(
            (
                "traversal",
                self._asset("bad-path", "../outside.png", RED_PNG),
            )
        )
        bad_hash = self._asset("bad-hash", "images/red.png", RED_PNG)
        bad_hash["sha256"] = "0" * 64
        cases.append(("sha", bad_hash))
        bad_size = self._asset("bad-size", "images/red.png", RED_PNG)
        bad_size["size_bytes"] = len(RED_PNG) + 1
        cases.append(("size", bad_size))
        bad_format = self._asset(
            "bad-format", "images/red.png", RED_PNG, format="JPEG"
        )
        cases.append(("declared-format", bad_format))
        disguised_path = self.source_root / "images" / "disguised.jpg"
        disguised_path.write_bytes(RED_PNG)
        cases.append(
            (
                "true-format",
                self._asset("disguised", "images/disguised.jpg", RED_PNG),
            )
        )
        link_path = self.source_root / "images" / "link.png"
        try:
            link_path.symlink_to(self.source_root / "images" / "red.png")
        except OSError:
            pass
        else:
            cases.append(("symlink", self._asset("link", "images/link.png", RED_PNG)))

        for label, asset in cases:
            with self.subTest(label=label):
                with self.assertRaises(ManifestImportError):
                    preflight_candidate_manifest(
                        self._manifest([self._item(assets=[asset])]),
                        db_path=self.db_path,
                        source_root=self.source_root,
                        asset_root=self.asset_root,
                    )

        with mock.patch.object(candidate_manifest_importer, "MAX_IMAGE_PIXELS", 1):
            with self.assertRaisesRegex(ManifestImportError, "40MP"):
                preflight_candidate_manifest(
                    self._manifest(),
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=self.asset_root,
                )

    def test_pptx_member_is_supported_and_external_relationship_is_rejected(self) -> None:
        deck_path = self.source_root / "deck.pptx"
        with zipfile.ZipFile(deck_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("ppt/media/image1.png", BLUE_PNG)
        ppt_asset = {
            "source_item_id": "ppt-image",
            "asset_type": "image",
            "size_bytes": len(BLUE_PNG),
            "sha256": hashlib.sha256(BLUE_PNG).hexdigest(),
            "source": {
                "kind": "pptx_member",
                "path": "deck.pptx",
                "member": "ppt/media/image1.png",
            },
        }
        report = preflight_candidate_manifest(
            self._manifest([self._item(assets=[ppt_asset])]),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(report["asset_count"], 1)

        with zipfile.ZipFile(deck_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("ppt/media/image1.png", BLUE_PNG)
            archive.writestr(
                "ppt/_rels/presentation.xml.rels",
                b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                b'<Relationship Id="rId1" TargetMode="External" Target="https://example.invalid"/>'
                b"</Relationships>",
            )
        with self.assertRaisesRegex(ManifestImportError, "外部关系"):
            preflight_candidate_manifest(
                self._manifest([self._item(assets=[ppt_asset])]),
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )

    def test_import_creates_candidates_not_products_and_replay_is_no_write(self) -> None:
        product, created = upsert_product(
            self.db_path, keycode="REAL-001", name_zh="正式产品"
        )
        self.assertTrue(created)
        manifest = self._manifest(
            [
                self._item(),
                self._item(
                    "candidate-002",
                    assets=[self._asset("asset-blue", "images/blue.png", BLUE_PNG)],
                ),
            ]
        )
        imported = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(imported["status"], "completed")
        self.assertEqual(imported["item_count"], 2)
        self.assertEqual(imported["asset_count"], 2)
        self.assertEqual(self._candidate_counts(), (2, 2, 2, 2, 6))
        self.assertEqual(
            [(item["id"], item["keycode"]) for item in list_products(self.db_path)],
            [(product["id"], "REAL-001")],
        )
        blob_files = sorted(
            path for path in self.asset_root.rglob("*") if path.is_file() and path.suffix == ".png"
        )
        self.assertEqual(len(blob_files), 2)
        before_db = self.db_path.read_bytes()
        before_files = [(path, path.read_bytes()) for path in blob_files]

        replay = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(replay["status"], "idempotent_replay")
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["writes_planned"], 0)
        self.assertEqual(self.db_path.read_bytes(), before_db)
        self.assertEqual([(path, path.read_bytes()) for path in blob_files], before_files)

    def test_completed_replay_fails_closed_when_any_audit_target_is_missing(self) -> None:
        manifest = self._manifest()
        imported = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(imported["status"], "completed")
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "DELETE FROM candidate_tags WHERE id = (SELECT MIN(id) FROM candidate_tags)"
            )
            connection.commit()
        before = self.db_path.read_bytes()

        with self.assertRaisesRegex(ManifestImportError, "逐项零写重放校验"):
            preflight_candidate_manifest(
                manifest,
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_same_sha_set_rejects_grouping_and_category_provenance_conflicts(self) -> None:
        assets = [
            self._asset("asset-red", "images/red.png", RED_PNG),
            self._asset("asset-blue", "images/blue.png", BLUE_PNG),
        ]
        original_item = self._item(
            assets=assets,
            grouping_kind="same_product_multiview",
        )
        original = self._manifest([original_item])
        import_candidate_manifest(
            original,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )

        grouping_conflict = self._item(
            "grouping-conflict",
            assets=assets,
            grouping_kind="variant_family",
        )
        with self.assertRaisesRegex(ManifestImportError, "分组类型"):
            preflight_candidate_manifest(
                self._manifest([grouping_conflict]),
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )

        provenance_conflict = self._item(
            "provenance-conflict",
            assets=assets,
            grouping_kind="same_product_multiview",
        )
        provenance_conflict["category"] = {
            "value": "午餐包",
            "source": "ai",
            "confidence": None,
            "evidence": ["different-audit#category"],
        }
        with self.assertRaisesRegex(ManifestImportError, "分类来源"):
            preflight_candidate_manifest(
                self._manifest([provenance_conflict]),
                db_path=self.db_path,
                source_root=self.source_root,
                asset_root=self.asset_root,
            )

    def test_failure_rolls_back_database_and_preserves_hash_verified_orphans(self) -> None:
        manifest = self._manifest(
            [
                self._item(),
                self._item(
                    "candidate-002",
                    assets=[self._asset("asset-blue", "images/blue.png", BLUE_PNG)],
                ),
            ]
        )
        from portal_tools.product_library import candidate_store

        original = candidate_store.create_candidate_for_import
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected failure")
            return original(*args, **kwargs)

        with mock.patch.object(
            candidate_store, "create_candidate_for_import", side_effect=fail_second
        ):
            with self.assertRaisesRegex(RuntimeError, "injected failure"):
                import_candidate_manifest(
                    manifest,
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=self.asset_root,
                )

        self.assertEqual(self._candidate_counts(), (0, 0, 0, 0, 0))
        orphan_files = sorted(
            path
            for path in self.asset_root.rglob("*")
            if path.is_file() and path.suffix == ".png"
        )
        self.assertEqual(len(orphan_files), 2)
        self.assertEqual(
            {hashlib.sha256(path.read_bytes()).hexdigest() for path in orphan_files},
            {hashlib.sha256(RED_PNG).hexdigest(), hashlib.sha256(BLUE_PNG).hexdigest()},
        )
        batch = get_candidate_import_batch_by_manifest(
            self.db_path, str(manifest["manifest_id"])
        )
        self.assertIsNotNone(batch)
        self.assertEqual(batch["status"], "rolled_back")

        retried = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(retried["recovered_batch_ids"], [])
        self.assertEqual(self._candidate_counts(), (2, 2, 2, 2, 6))

    def test_interrupted_batch_can_adopt_only_its_exact_hash_verified_orphan(self) -> None:
        manifest = self._manifest()
        manifest_id = str(manifest["manifest_id"])
        ensure_candidate_store(self.db_path)
        batch = create_candidate_import_batch(
            self.db_path,
            idempotency_key=f"candidate-manifest-v1:{manifest_id}",
            manifest_hash=manifest_id,
            source_name="candidate-manifest-v1.json",
        )
        update_candidate_import_batch(
            self.db_path, batch["id"], status="processing", summary={}
        )
        digest = hashlib.sha256(RED_PNG).hexdigest()
        orphan_path = (
            self.asset_root
            / "candidate_pool"
            / "blobs"
            / digest[:2]
            / f"{digest}.png"
        )
        orphan_path.parent.mkdir(parents=True)
        orphan_path.write_bytes(RED_PNG)

        imported = import_candidate_manifest(
            manifest,
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(imported["status"], "completed")
        self.assertEqual(imported["recovered_batch_ids"], [str(batch["id"])])
        self.assertEqual(self._candidate_counts(), (1, 1, 1, 1, 3))
        self.assertTrue(orphan_path.is_file())

    def test_post_replace_failure_keeps_orphan_for_same_manifest_recovery(self) -> None:
        with mock.patch.object(
            candidate_manifest_importer,
            "_verify_existing_blob",
            side_effect=ManifestImportError("injected post-write verification failure"),
        ):
            with self.assertRaisesRegex(ManifestImportError, "post-write"):
                import_candidate_manifest(
                    self._manifest(),
                    db_path=self.db_path,
                    source_root=self.source_root,
                    asset_root=self.asset_root,
                )

        self.assertEqual(self._candidate_counts(), (0, 0, 0, 0, 0))
        orphan_files = [
            path
            for path in self.asset_root.rglob("*")
            if path.is_file() and path.suffix == ".png"
        ]
        self.assertEqual(len(orphan_files), 1)
        self.assertEqual(orphan_files[0].read_bytes(), RED_PNG)

        retried = import_candidate_manifest(
            self._manifest(),
            db_path=self.db_path,
            source_root=self.source_root,
            asset_root=self.asset_root,
        )
        self.assertEqual(retried["status"], "completed")


if __name__ == "__main__":
    unittest.main()
