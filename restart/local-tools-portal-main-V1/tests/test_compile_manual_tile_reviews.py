from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from scripts.build_manual_review_batch_templates import (
    _sheet_manifest_id,
    build_batch_templates,
)
from scripts.build_manual_visual_selection_report import MANUAL_SNAPSHOT_SCHEMA_VERSION
from scripts.compile_manual_tile_reviews import (
    JSONL_REVIEW_SCHEMA_VERSION,
    REVIEW_BINDING_SCHEMA_VERSION,
    TSV_COLUMNS,
    TileReviewCompileError,
    _cleanup_staging_directory,
    compile_tile_reviews,
)
from scripts.manual_visual_review_ledger import (
    FREEZE_IMAGE_SCHEMA_VERSION,
    FREEZE_LIBRARY_SCHEMA_VERSION,
    TREND_KEY_CATALOG_SCHEMA_VERSION,
    canonical_bytes,
    digest_value,
    import_annotations,
    initialize_ledger,
)


class CompileManualTileReviewsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.candidate_id = str(uuid.uuid4())
        self.asset_specs = [
            {
                "entity_kind": "product",
                "entity_id": "1",
                "lifecycle": "sampling",
                "asset_id": "11",
                "sha256": "a" * 64,
                "size": 10,
                "sort_order": 0,
                "header": "ok",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "1",
                "lifecycle": "sampling",
                "asset_id": "12",
                "sha256": "b" * 64,
                "size": 11,
                "sort_order": 1,
                "header": "ok",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "2",
                "lifecycle": "sampling",
                "asset_id": "21",
                "sha256": "a" * 64,
                "size": 10,
                "sort_order": 0,
                "header": "ok",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "3",
                "lifecycle": "sampling",
                "asset_id": "31",
                "sha256": "c" * 64,
                "size": 13,
                "sort_order": 0,
                "header": "ok",
                "safety": "decompression_bomb_warning",
            },
            {
                "entity_kind": "candidate_item",
                "entity_id": self.candidate_id,
                "lifecycle": "candidate",
                "asset_id": "c1",
                "sha256": "d" * 64,
                "size": 12,
                "sort_order": 0,
                "header": "unreadable",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "5",
                "lifecycle": "sampling",
                "asset_id": "51",
                "sha256": "5" * 64,
                "size": 14,
                "sort_order": 0,
                "header": "ok",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "5",
                "lifecycle": "sampling",
                "asset_id": "52",
                "sha256": "6" * 64,
                "size": 15,
                "sort_order": 1,
                "header": "unreadable",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "6",
                "lifecycle": "sampling",
                "asset_id": "61",
                "sha256": "7" * 64,
                "size": 16,
                "sort_order": 0,
                "header": "unreadable",
                "safety": "",
            },
            {
                "entity_kind": "product",
                "entity_id": "6",
                "lifecycle": "sampling",
                "asset_id": "62",
                "sha256": "7" * 64,
                "size": 16,
                "sort_order": 1,
                "header": "unreadable",
                "safety": "",
            },
        ]
        self.entity_specs = [
            {
                "entity_kind": "candidate_item",
                "entity_id": self.candidate_id,
                "lifecycle": "candidate",
                "visual_status": "header_unreadable",
            },
            {
                "entity_kind": "product",
                "entity_id": "1",
                "lifecycle": "sampling",
                "visual_status": "header_parse_ok",
            },
            {
                "entity_kind": "product",
                "entity_id": "2",
                "lifecycle": "sampling",
                "visual_status": "header_parse_ok",
            },
            {
                "entity_kind": "product",
                "entity_id": "3",
                "lifecycle": "sampling",
                "visual_status": "header_parse_ok",
            },
            {
                "entity_kind": "product",
                "entity_id": "4",
                "lifecycle": "shipped",
                "visual_status": "no_image",
            },
            {
                "entity_kind": "product",
                "entity_id": "5",
                "lifecycle": "sampling",
                "visual_status": "partial_header_parse",
            },
            {
                "entity_kind": "product",
                "entity_id": "6",
                "lifecycle": "sampling",
                "visual_status": "header_unreadable",
            },
        ]
        self.library_rows = self._freeze_library_rows()
        self.image_rows = self._freeze_image_rows()
        self.snapshot = self._snapshot()

        self.library_path = self.root / "library_manifest.jsonl"
        self.image_path = self.root / "image_manifest.jsonl"
        library_payload = self._write_jsonl(self.library_path, self.library_rows)
        image_payload = self._write_jsonl(self.image_path, self.image_rows)
        trend_catalog = {
            "schema_version": TREND_KEY_CATALOG_SCHEMA_VERSION,
            "trend_keys": ["trend-a", "trend-b"],
        }
        self.ledger = initialize_ledger(
            snapshot_value=self.snapshot,
            snapshot_payload=canonical_bytes(self.snapshot),
            freeze_library_rows=self.library_rows,
            freeze_library_payload=library_payload,
            freeze_image_rows=self.image_rows,
            freeze_image_payload=image_payload,
            trend_key_catalog=trend_catalog,
        )
        self.ledger_path = self.root / "ledger.json"
        self.ledger_path.write_bytes(canonical_bytes(self.ledger) + b"\n")

        self.main_manifest = self.root / "main-sheet-manifest.jsonl"
        self.safety_manifest = self.root / "safety-sheet-manifest.jsonl"
        self.main_sheet_sha = "e" * 64
        self.safety_sheet_sha = "9" * 64
        self._write_jsonl(
            self.main_manifest,
            [
                self._contact_row(
                    [self.asset_specs[0], self.asset_specs[2]],
                    cell_index=1,
                    sheet_sha=self.main_sheet_sha,
                ),
                self._contact_row(
                    [self.asset_specs[1]],
                    cell_index=2,
                    sheet_sha=self.main_sheet_sha,
                ),
                self._contact_row(
                    [self.asset_specs[4]],
                    cell_index=3,
                    sheet_sha=self.main_sheet_sha,
                ),
                self._contact_row(
                    [self.asset_specs[5]],
                    cell_index=4,
                    sheet_sha=self.main_sheet_sha,
                ),
                self._contact_row(
                    [self.asset_specs[6]],
                    cell_index=5,
                    sheet_sha=self.main_sheet_sha,
                ),
                self._contact_row(
                    [self.asset_specs[7], self.asset_specs[8]],
                    cell_index=6,
                    sheet_sha=self.main_sheet_sha,
                ),
            ],
        )
        self._write_jsonl(
            self.safety_manifest,
            [
                self._contact_row(
                    [self.asset_specs[3]],
                    cell_index=1,
                    sheet_sha=self.safety_sheet_sha,
                )
            ],
        )
        self.batch_dir = self.root / "batches"
        build_batch_templates(
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            sheet_manifest_paths=[self.main_manifest, self.safety_manifest],
            output_dir=self.batch_dir,
        )
        self.batch_manifest = self.batch_dir / "batch_manifest.json"

        self.main_review_dir = self.root / "reviews" / "main"
        self.safety_review_dir = self.root / "reviews" / "safety"
        self.main_review_dir.mkdir(parents=True)
        self.safety_review_dir.mkdir(parents=True)
        self.main_reviews = self._main_review_rows()
        self.main_review_path = self.main_review_dir / "sheet-0001.jsonl"
        self._write_jsonl(self.main_review_path, self.main_reviews)
        self.safety_review_path = self.safety_review_dir / "sheet-0001.tsv"
        self._write_safety_tsv(self.safety_review_path)
        self.binding_dir = self.root / "review-bindings"
        self.binding_dir.mkdir()
        self.main_binding_path = self.binding_dir / "main.json"
        self.safety_binding_path = self.binding_dir / "safety.json"
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        self._write_review_binding(
            self.safety_binding_path,
            namespace="safety",
            sheet_manifest=self.safety_manifest,
            review_paths=[self.safety_review_path],
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> bytes:
        payload = b"\n".join(canonical_bytes(row) for row in rows) + b"\n"
        path.write_bytes(payload)
        return payload

    @staticmethod
    def _write_review_binding(
        path: Path,
        *,
        namespace: str,
        sheet_manifest: Path,
        review_paths: list[Path],
    ) -> None:
        sheet_shas: dict[str, str] = {}
        for line in sheet_manifest.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            sheet_file = row["sheet_file"]
            previous = sheet_shas.setdefault(sheet_file, row["sheet_sha256"])
            if previous != row["sheet_sha256"]:
                raise AssertionError("fixture sheet SHA mismatch")
        reviews = []
        for review_path in review_paths:
            sheet_file = f"{review_path.stem}.png"
            reviews.append(
                {
                    "review_file": review_path.name,
                    "review_sha256": hashlib.sha256(
                        review_path.read_bytes()
                    ).hexdigest(),
                    "sheet_file": sheet_file,
                    "sheet_sha256": sheet_shas[sheet_file],
                }
            )
        value = {
            "schema_version": REVIEW_BINDING_SCHEMA_VERSION,
            "namespace": namespace,
            "sheet_manifest_id": _sheet_manifest_id(sheet_manifest.absolute()),
            "sheet_manifest_sha256": hashlib.sha256(
                sheet_manifest.read_bytes()
            ).hexdigest(),
            "reviews": reviews,
        }
        path.write_bytes(canonical_bytes(value) + b"\n")

    def _assets_for(self, entity: dict[str, str]) -> list[dict[str, object]]:
        return [
            asset
            for asset in self.asset_specs
            if asset["entity_kind"] == entity["entity_kind"]
            and asset["entity_id"] == entity["entity_id"]
        ]

    def _freeze_library_rows(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for ordinal, entity in enumerate(self.entity_specs, start=1):
            assets = self._assets_for(entity)
            rows.append(
                {
                    "actual_image_bytes": sum(int(asset["size"]) for asset in assets),
                    "eligible_state": "active",
                    "entity_id": entity["entity_id"],
                    "entity_kind": (
                        "candidate"
                        if entity["entity_kind"] == "candidate_item"
                        else "product"
                    ),
                    "existing_category": {
                        "reference_only": True,
                        "category_id": None,
                        "category_name": "OLD-CATEGORY",
                        "category_source": "legacy",
                        "confidence": 1,
                    },
                    "existing_description": {
                        "reference_only": True,
                        "name_zh": "OLD-NAME",
                        "name_en": "OLD-NAME-EN",
                        "material": "OLD-MATERIAL",
                    },
                    "header_parse_ok_count": sum(
                        asset["header"] == "ok" for asset in assets
                    ),
                    "identity": {"fixture": entity["entity_id"]},
                    "image_asset_ids": [asset["asset_id"] for asset in assets],
                    "image_count": len(assets),
                    "import_lineage": {"fixture": True},
                    "lifecycle": entity["lifecycle"],
                    "ordinal": ordinal,
                    "primary_asset_id": assets[0]["asset_id"] if assets else None,
                    "processing_batch_id": "fixture-batch",
                    "schema_version": FREEZE_LIBRARY_SCHEMA_VERSION,
                    "visual_status": entity["visual_status"],
                }
            )
        return rows

    def _freeze_image_rows(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for ordinal, asset in enumerate(self.asset_specs, start=1):
            unreadable = asset["header"] == "unreadable"
            rows.append(
                {
                    "actual": {
                        "error_type": "fixture" if unreadable else "",
                        "format": "" if unreadable else "PNG",
                        "frame_count": 0 if unreadable else 1,
                        "header_parse_status": asset["header"],
                        "height": None if unreadable else 32,
                        "mode": "" if unreadable else "RGB",
                        "safety_flag": asset["safety"],
                        "sha256": asset["sha256"],
                        "size_bytes": asset["size"],
                        "width": None if unreadable else 32,
                    },
                    "asset_id": asset["asset_id"],
                    "asset_role": "primary" if asset["sort_order"] == 0 else "gallery",
                    "asset_type": "image",
                    "database_metadata": {
                        "reference_only": True,
                        "sha256": asset["sha256"],
                        "size_bytes": asset["size"],
                    },
                    "database_sha_matches_actual": True,
                    "database_size_matches_actual": True,
                    "entity_id": asset["entity_id"],
                    "entity_kind": (
                        "candidate"
                        if asset["entity_kind"] == "candidate_item"
                        else "product"
                    ),
                    "import_batch_ids": [],
                    "is_primary": asset["sort_order"] == 0,
                    "lifecycle": asset["lifecycle"],
                    "ordinal": ordinal,
                    "original_name": f"{asset['asset_id']}.png",
                    "processing_batch_id": "fixture-batch",
                    "schema_version": FREEZE_IMAGE_SCHEMA_VERSION,
                    "sort_order": asset["sort_order"],
                    "stored_relpath": f"assets/{asset['asset_id']}.png",
                }
            )
        return rows

    def _snapshot(self) -> dict[str, object]:
        library: list[dict[str, object]] = []
        for entity in sorted(
            self.entity_specs,
            key=lambda row: (row["entity_kind"], row["entity_id"]),
        ):
            snapshot = {"fixture_identity": entity["entity_id"]}
            library.append(
                {
                    "entity_kind": entity["entity_kind"],
                    "entity_id": entity["entity_id"],
                    "lifecycle_status": (
                        "candidate_item"
                        if entity["entity_kind"] == "candidate_item"
                        else entity["lifecycle"]
                    ),
                    "entity_snapshot": snapshot,
                    "entity_snapshot_sha256": digest_value(snapshot),
                }
            )
        images: list[dict[str, object]] = []
        for asset in sorted(
            self.asset_specs,
            key=lambda row: (
                row["entity_kind"],
                row["entity_id"],
                row["sort_order"],
                row["asset_id"],
            ),
        ):
            kind = asset["entity_kind"]
            entity_id = asset["entity_id"]
            asset_id = asset["asset_id"]
            images.append(
                {
                    "asset_key": f"{kind}:{entity_id}:{asset_id}",
                    "entity_kind": kind,
                    "entity_id": entity_id,
                    "asset_id": asset_id,
                    "asset_role": "primary" if asset["sort_order"] == 0 else "gallery",
                    "original_name": f"{asset_id}.png",
                    "stored_relpath": f"assets/{asset_id}.png",
                    "mimetype": "image/png",
                    "sort_order": asset["sort_order"],
                    "declared_size_bytes": asset["size"],
                    "actual_size_bytes": asset["size"],
                    "declared_sha256": asset["sha256"],
                    "content_sha256": asset["sha256"],
                    "file_status": "available",
                }
            )
        return {
            "schema_version": MANUAL_SNAPSHOT_SCHEMA_VERSION,
            "library_manifest_sha256": digest_value(library),
            "image_manifest_sha256": digest_value(images),
            "eligible_totals": {
                "candidate_item": 1,
                "sampling": 5,
                "shipped": 1,
                "total": 7,
            },
            "image_total": len(images),
            "library_manifest": library,
            "image_manifest": images,
        }

    @staticmethod
    def _asset_key(asset: dict[str, object]) -> str:
        return f"{asset['entity_kind']}:{asset['entity_id']}:{asset['asset_id']}"

    def _linked_asset(self, asset: dict[str, object]) -> dict[str, object]:
        safe = bool(asset["safety"])
        safe_sha = "f" * 64 if safe else ""
        safe_path = f"safe/{asset['asset_id']}.png" if safe else ""
        return {
            "actual_sha256": asset["sha256"],
            "asset_id": asset["asset_id"],
            "asset_key": self._asset_key(asset),
            "content_sha256": asset["sha256"],
            "entity_id": asset["entity_id"],
            "entity_kind": asset["entity_kind"],
            "expected_size_bytes": asset["size"],
            "header_parse_status": asset["header"],
            "manifest_path": f"assets/{asset['asset_id']}.png",
            "review_path": safe_path or f"assets/{asset['asset_id']}.png",
            "reviewable": asset["header"] != "unreadable",
            "safe_thumbnail_relpath": safe_path,
            "safe_thumbnail_sha256": safe_sha,
            "safety_flag": asset["safety"],
            "stored_relpath": f"assets/{asset['asset_id']}.png",
        }

    def _contact_row(
        self,
        assets: list[dict[str, object]],
        *,
        cell_index: int,
        sheet_sha: str,
        sheet_file: str = "sheet-0001.png",
        sheet_index: int = 1,
    ) -> dict[str, object]:
        linked = [self._linked_asset(asset) for asset in assets]
        primary = assets[0]
        unreadable = primary["header"] == "unreadable"
        safe = bool(primary["safety"])
        render_status = (
            "unreadable" if unreadable else "safe_thumbnail" if safe else "rendered"
        )
        safe_sha = "f" * 64 if safe else ""
        safe_path = f"safe/{primary['asset_id']}.png" if safe else ""
        return {
            "actual_sha256": primary["sha256"],
            "asset_id": primary["asset_id"],
            "asset_key": self._asset_key(primary),
            "asset_keys": [self._asset_key(asset) for asset in assets],
            "cell_index": cell_index,
            "column": (cell_index - 1) % 6 + 1,
            "content_sha256": primary["sha256"],
            "entity_id": primary["entity_id"],
            "entity_kind": primary["entity_kind"],
            "expected_size_bytes": primary["size"],
            "header_parse_status": primary["header"],
            "linked_assets": linked,
            "linked_count": len(linked),
            "manifest_path": f"assets/{primary['asset_id']}.png",
            "primary_asset_key": self._asset_key(primary),
            "render_status": render_status,
            "review_path": safe_path or f"assets/{primary['asset_id']}.png",
            "reviewable": not unreadable,
            "row": (cell_index - 1) // 6 + 1,
            "safe_thumbnail_relpath": safe_path,
            "safe_thumbnail_sha256": safe_sha,
            "safety_flag": primary["safety"],
            "schema_version": 1,
            "sheet_file": sheet_file,
            "sheet_index": sheet_index,
            "sheet_sha256": sheet_sha,
            "source_height": 32,
            "source_width": 32,
            "stored_relpath": f"assets/{primary['asset_id']}.png",
        }

    def _review_row(
        self,
        cell_index: int,
        *,
        category: str,
        relevance: str,
        trend_cues: list[str],
        blank: bool = False,
    ) -> dict[str, object]:
        return {
            "schema_version": JSONL_REVIEW_SCHEMA_VERSION,
            "sheet_file": "sheet-0001.png",
            "sheet_sha256": self.main_sheet_sha,
            "cell_index": cell_index,
            "category_observation": "" if blank else category,
            "colors": [] if blank else ["浅蓝"],
            "material_evidence": (
                []
                if blank
                else [
                    {
                        "classification": "visible_structure_composition_unknown",
                        "observation": "可见硬质表面，成分未知",
                    }
                ]
            ),
            "forms": [] if blank else ["圆润"],
            "surfaces": [] if blank else ["光洁"],
            "patterns": [],
            "crafts": [],
            "scenes": [] if blank else ["户外"],
            "trend_cues": [] if blank else trend_cues,
            "summer28_relevance": "unassessed" if blank else relevance,
            "uncertainties": [] if blank else ["材质成分未知"],
        }

    def _main_review_rows(self) -> list[dict[str, object]]:
        return [
            self._review_row(
                1,
                category="杯具正面观察",
                relevance="direct",
                trend_cues=["trend-a"],
            ),
            self._review_row(
                2,
                category="杯具侧面观察",
                relevance="direct",
                trend_cues=["trend-a"],
            ),
            self._review_row(
                3,
                category="",
                relevance="unassessed",
                trend_cues=[],
                blank=True,
            ),
            self._review_row(
                4,
                category="部分可读实体的可读图片",
                relevance="supporting",
                trend_cues=["trend-b"],
            ),
            self._review_row(
                5,
                category="",
                relevance="unassessed",
                trend_cues=[],
                blank=True,
            ),
            self._review_row(
                6,
                category="",
                relevance="unassessed",
                trend_cues=[],
                blank=True,
            ),
        ]

    @staticmethod
    def _write_safety_tsv(path: Path) -> None:
        row = [
            "1",
            "安全缩略图观察",
            "红色",
            "明确",
            "缩略图可见硬质表面",
            "圆形",
            "光洁",
            "-",
            "-",
            "户外",
            "trend-b",
            "supporting",
            "成分未知",
        ]
        path.write_text(
            "\t".join(TSV_COLUMNS) + "\n" + "\t".join(row) + "\n",
            encoding="utf-8",
        )

    def _compile(
        self,
        output: Path,
        *,
        main_path: Path | None = None,
        safety_path: Path | None = None,
        use_directories: bool = False,
        unqualified_main: bool = False,
        review_binding_manifests: dict[str, Path] | None = None,
    ) -> dict[str, object]:
        tile_reviews: list[tuple[str | None, Path]] = []
        directories: dict[str, Path] = {}
        if use_directories:
            directories = {
                "main": self.main_review_dir,
                "safety": self.safety_review_dir,
            }
        else:
            tile_reviews = [
                (
                    None if unqualified_main else "main",
                    main_path or self.main_review_path,
                ),
                ("safety", safety_path or self.safety_review_path),
            ]
        return compile_tile_reviews(
            ledger_path=self.ledger_path,
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            batch_manifest_path=self.batch_manifest,
            sheet_manifests={
                "main": self.main_manifest,
                "safety": self.safety_manifest,
            },
            review_binding_manifests=(
                review_binding_manifests
                if review_binding_manifests is not None
                else {
                    "main": self.main_binding_path,
                    "safety": self.safety_binding_path,
                }
            ),
            tile_reviews=tile_reviews,
            tile_review_directories=directories,
            output_path=output,
        )

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, object]]:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_compiles_jsonl_tsv_linked_assets_and_special_entities(self) -> None:
        output = self.root / "annotations.jsonl"
        summary = self._compile(output, use_directories=True)

        self.assertEqual(7, summary["entity_total"])
        self.assertEqual(9, summary["asset_total"])
        self.assertEqual(7, summary["tile_total"])
        self.assertEqual(2, summary["review_file_binding_total"])
        self.assertEqual(1, summary["safe_thumbnail_asset_total"])
        self.assertEqual(4, summary["unreadable_asset_total"])
        self.assertEqual(0o600, stat.S_IMODE(output.stat().st_mode))
        self.assertEqual(
            hashlib.sha256(output.read_bytes()).hexdigest(),
            summary["annotation_jsonl_sha256"],
        )

        annotations = self._read_jsonl(output)
        product_one = next(
            row
            for row in annotations
            if row["entity_kind"] == "product" and row["entity_id"] == "1"
        )
        self.assertEqual("reviewed", product_one["review_state"])
        self.assertEqual(2, len(product_one["asset_reviews"]))
        self.assertEqual(2, len(product_one["evidence"]))
        self.assertTrue(all(row["level"] == "V" for row in product_one["evidence"]))
        self.assertTrue(all(len(row["asset_keys"]) == 1 for row in product_one["evidence"]))
        self.assertEqual(
            [{
                "classification": "结构可见成分未知",
                "observation": "可见硬质表面，成分未知",
            }],
            product_one["visual_observations"]["material_evidence"],
        )
        evidence_text = json.dumps(product_one["evidence"], ensure_ascii=False)
        self.assertIn("杯具正面观察", evidence_text)
        self.assertIn("sheet-sha256=" + self.main_sheet_sha, evidence_text)
        self.assertIn("visible_structure_composition_unknown", evidence_text)
        without_evidence = copy.deepcopy(product_one)
        without_evidence["evidence"] = []
        self.assertNotIn(
            "杯具正面观察", json.dumps(without_evidence, ensure_ascii=False)
        )

        product_two = next(
            row
            for row in annotations
            if row["entity_kind"] == "product" and row["entity_id"] == "2"
        )
        self.assertEqual(
            ["product:2:21"], product_two["evidence"][0]["asset_keys"]
        )
        safety = next(
            row
            for row in annotations
            if row["entity_kind"] == "product" and row["entity_id"] == "3"
        )
        self.assertEqual("reviewed", safety["asset_reviews"][0]["status"])
        self.assertIn("safe-thumbnail-sha256=" + "f" * 64, safety["evidence"][0]["statement"])
        no_image = next(
            row
            for row in annotations
            if row["entity_kind"] == "product" and row["entity_id"] == "4"
        )
        self.assertEqual("unreviewable", no_image["review_state"])
        self.assertEqual([], no_image["asset_reviews"])
        unreadable = next(
            row for row in annotations if row["entity_kind"] == "candidate_item"
        )
        self.assertEqual("unreviewable", unreadable["review_state"])
        self.assertEqual("unreadable", unreadable["asset_reviews"][0]["status"])

        partial = next(
            row
            for row in annotations
            if row["entity_kind"] == "product" and row["entity_id"] == "5"
        )
        self.assertEqual("unreviewable", partial["review_state"])
        self.assertEqual(
            ["reviewed", "unreadable"],
            [row["status"] for row in partial["asset_reviews"]],
        )
        self.assertEqual(
            [["product:5:51"]],
            [row["asset_keys"] for row in partial["evidence"]],
        )
        all_unreadable = next(
            row
            for row in annotations
            if row["entity_kind"] == "product" and row["entity_id"] == "6"
        )
        self.assertEqual("unreviewable", all_unreadable["review_state"])
        self.assertEqual(
            ["unreadable", "unreadable"],
            [row["status"] for row in all_unreadable["asset_reviews"]],
        )
        self.assertEqual([], all_unreadable["evidence"])
        self.assertTrue(
            all(
                not values
                for values in all_unreadable["visual_observations"].values()
            )
        )
        self.assertEqual([], all_unreadable["trend_cues"])
        self.assertEqual("unassessed", all_unreadable["summer28_relevance"])

        imported = import_annotations(
            self.ledger,
            annotations,
            annotation_payload=output.read_bytes(),
        )
        self.assertTrue(all(entity["state"] != "pending" for entity in imported["entities"]))

    def test_supports_single_sheet_manifest_serialization(self) -> None:
        combined_manifest = self.root / "combined-sheet-manifest.jsonl"
        combined_rows = [
            json.loads(line)
            for line in self.main_manifest.read_text(encoding="utf-8").splitlines()
        ]
        combined_rows.append(
            self._contact_row(
                [self.asset_specs[3]],
                cell_index=1,
                sheet_sha=self.safety_sheet_sha,
                sheet_file="sheet-0002.png",
                sheet_index=2,
            )
        )
        self._write_jsonl(combined_manifest, combined_rows)
        batch_dir = self.root / "single-source-batches"
        build_batch_templates(
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            sheet_manifest_paths=[combined_manifest],
            output_dir=batch_dir,
        )
        reviews = self.root / "single-source-reviews"
        reviews.mkdir()
        self._write_jsonl(reviews / "sheet-0001.jsonl", self.main_reviews)
        self._write_safety_tsv(reviews / "sheet-0002.tsv")
        binding_path = self.root / "single-source-review-binding.json"
        self._write_review_binding(
            binding_path,
            namespace="main",
            sheet_manifest=combined_manifest,
            review_paths=[
                reviews / "sheet-0001.jsonl",
                reviews / "sheet-0002.tsv",
            ],
        )
        output = self.root / "single-source-annotations.jsonl"

        summary = compile_tile_reviews(
            ledger_path=self.ledger_path,
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            batch_manifest_path=batch_dir / "batch_manifest.json",
            sheet_manifests={"main": combined_manifest},
            review_binding_manifests={"main": binding_path},
            tile_reviews=[],
            tile_review_directories={"main": reviews},
            output_path=output,
        )

        self.assertEqual(1, summary["sheet_manifest_total"])
        self.assertEqual(2, summary["sheet_total"])
        self.assertEqual(7, len(self._read_jsonl(output)))

    def test_tsv_dash_is_an_empty_value_not_a_trend_key(self) -> None:
        lines = self.safety_review_path.read_text(encoding="utf-8").splitlines()
        row = lines[1].split("\t")
        row[8] = "- "
        row[10] = "-"
        row[11] = "unassessed"
        self.safety_review_path.write_text(
            lines[0] + "\n" + "\t".join(row) + "\n", encoding="utf-8"
        )
        self._write_review_binding(
            self.safety_binding_path,
            namespace="safety",
            sheet_manifest=self.safety_manifest,
            review_paths=[self.safety_review_path],
        )
        output = self.root / "dash-empty.jsonl"

        self._compile(output)

        safety = next(
            annotation
            for annotation in self._read_jsonl(output)
            if annotation["entity_kind"] == "product"
            and annotation["entity_id"] == "3"
        )
        self.assertEqual([], safety["trend_cues"])

    def test_requires_exact_bindings_and_rejects_changed_review_bytes(self) -> None:
        with self.assertRaisesRegex(TileReviewCompileError, "逐namespace精确覆盖"):
            self._compile(
                self.root / "missing-binding.jsonl",
                review_binding_manifests={"main": self.main_binding_path},
            )

        changed_main = copy.deepcopy(self.main_reviews)
        changed_main[0]["category_observation"] = "绑定之后改过的JSONL"
        self._write_jsonl(self.main_review_path, changed_main)
        with self.assertRaisesRegex(TileReviewCompileError, "文件 SHA-256.*漂移"):
            self._compile(self.root / "changed-jsonl.jsonl")

        self._write_jsonl(self.main_review_path, self.main_reviews)
        safety_lines = self.safety_review_path.read_text(encoding="utf-8").splitlines()
        safety_row = safety_lines[1].split("\t")
        safety_row[1] = "绑定之后改过的TSV"
        self.safety_review_path.write_text(
            safety_lines[0] + "\n" + "\t".join(safety_row) + "\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(TileReviewCompileError, "文件 SHA-256.*漂移"):
            self._compile(self.root / "changed-tsv.jsonl")

    def test_old_jsonl_rejects_contact_manifest_remap_with_same_sheet_sha(self) -> None:
        rows = self._read_jsonl(self.main_manifest)
        for field in ("cell_index", "row", "column"):
            rows[0][field], rows[1][field] = rows[1][field], rows[0][field]
        self._write_jsonl(self.main_manifest, rows)
        remapped_batches = self.root / "remapped-batches"
        build_batch_templates(
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            sheet_manifest_paths=[self.main_manifest, self.safety_manifest],
            output_dir=remapped_batches,
        )
        self.batch_manifest = remapped_batches / "batch_manifest.json"

        with self.assertRaisesRegex(
            TileReviewCompileError, "未绑定当前 contact manifest"
        ):
            self._compile(self.root / "stale-jsonl-remap.jsonl")

    def test_old_tsv_rejects_changed_contact_sheet_sha(self) -> None:
        safety_rows = self._read_jsonl(self.safety_manifest)
        safety_rows[0]["sheet_sha256"] = "8" * 64
        self._write_jsonl(self.safety_manifest, safety_rows)
        rebuilt_batches = self.root / "changed-sheet-batches"
        build_batch_templates(
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            sheet_manifest_paths=[self.main_manifest, self.safety_manifest],
            output_dir=rebuilt_batches,
        )
        self.batch_manifest = rebuilt_batches / "batch_manifest.json"

        with self.assertRaisesRegex(
            TileReviewCompileError, "未绑定当前 contact manifest"
        ):
            self._compile(self.root / "stale-tsv-sheet.jsonl")

    def test_raw_trend_keys_must_already_be_exact_canonical_values(self) -> None:
        bad_json = copy.deepcopy(self.main_reviews)
        bad_json[0]["trend_cues"] = [" trend-a"]
        self._write_jsonl(self.main_review_path, bad_json)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "canonical trend key"):
            self._compile(self.root / "raw-json-trend.jsonl")

        self._write_jsonl(self.main_review_path, self.main_reviews)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        lines = self.safety_review_path.read_text(encoding="utf-8").splitlines()
        row = lines[1].split("\t")
        row[10] = "trend-b "
        self.safety_review_path.write_text(
            lines[0] + "\n" + "\t".join(row) + "\n", encoding="utf-8"
        )
        self._write_review_binding(
            self.safety_binding_path,
            namespace="safety",
            sheet_manifest=self.safety_manifest,
            review_paths=[self.safety_review_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "canonical trend key"):
            self._compile(self.root / "raw-tsv-trend.jsonl")

        row[10] = "trend-a|trend-b"
        self.safety_review_path.write_text(
            lines[0] + "\n" + "\t".join(row) + "\n", encoding="utf-8"
        )
        self._write_review_binding(
            self.safety_binding_path,
            namespace="safety",
            sheet_manifest=self.safety_manifest,
            review_paths=[self.safety_review_path],
        )
        output = self.root / "canonical-tsv-trends.jsonl"
        self._compile(output)
        safety = next(
            annotation
            for annotation in self._read_jsonl(output)
            if annotation["entity_kind"] == "product"
            and annotation["entity_id"] == "3"
        )
        self.assertEqual(["trend-a", "trend-b"], safety["trend_cues"])

    def test_rejects_input_and_output_symlink_components(self) -> None:
        real_reviews = self.root / "real-reviews"
        real_reviews.mkdir()
        copied_review = real_reviews / self.main_review_path.name
        copied_review.write_bytes(self.main_review_path.read_bytes())
        linked_reviews = self.root / "linked-reviews"
        linked_reviews.symlink_to(real_reviews, target_is_directory=True)
        with self.assertRaisesRegex(TileReviewCompileError, "安全打开|符号链接"):
            self._compile(
                self.root / "symlink-input.jsonl",
                main_path=linked_reviews / copied_review.name,
            )

        linked_binding = self.root / "linked-main-binding.json"
        linked_binding.symlink_to(self.main_binding_path)
        with self.assertRaisesRegex(TileReviewCompileError, "非符号链接"):
            self._compile(
                self.root / "symlink-binding.jsonl",
                review_binding_manifests={
                    "main": linked_binding,
                    "safety": self.safety_binding_path,
                },
            )

        real_output = self.root / "real-output"
        real_output.mkdir()
        linked_output = self.root / "linked-output"
        linked_output.symlink_to(real_output, target_is_directory=True)
        with self.assertRaisesRegex(TileReviewCompileError, "安全打开|符号链接"):
            self._compile(linked_output / "annotations.jsonl")

        writable_output = self.root / "world-writable-output"
        writable_output.mkdir()
        writable_output.chmod(0o777)
        try:
            with self.assertRaisesRegex(TileReviewCompileError, "group/other"):
                self._compile(writable_output / "annotations.jsonl")
        finally:
            writable_output.chmod(0o700)

    def test_keyboard_interrupt_and_system_exit_leave_no_final_or_staging(self) -> None:
        output = self.root / "interrupted.jsonl"
        real_write = os.write
        calls = 0
        final_visibility: list[bool] = []

        def interrupt_after_partial_write(descriptor: int, value: bytes) -> int:
            nonlocal calls
            calls += 1
            final_visibility.append(output.exists())
            if calls == 1:
                return real_write(descriptor, value[:17])
            raise KeyboardInterrupt()

        with mock.patch(
            "scripts.compile_manual_tile_reviews.os.write",
            side_effect=interrupt_after_partial_write,
        ):
            with self.assertRaises(KeyboardInterrupt):
                self._compile(output)
        self.assertFalse(output.exists())
        self.assertEqual([False, False], final_visibility)
        self.assertEqual([], list(self.root.glob(".tile-review-staging-*")))

        system_exit_output = self.root / "system-exit.jsonl"
        with mock.patch(
            "scripts.compile_manual_tile_reviews.os.write",
            side_effect=SystemExit("fixture"),
        ):
            with self.assertRaises(SystemExit):
                self._compile(system_exit_output)
        self.assertFalse(system_exit_output.exists())
        self.assertEqual([], list(self.root.glob(".tile-review-staging-*")))

    def test_staging_cleanup_does_not_delete_pathname_replacement(self) -> None:
        parent_descriptor = os.open(
            self.root,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0),
        )
        stage_name = ".tile-review-staging-fixture"
        moved_name = stage_name + "-moved"
        os.mkdir(stage_name, 0o700, dir_fd=parent_descriptor)
        stage_descriptor = os.open(
            stage_name,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_descriptor,
        )
        stage_identity = (
            os.fstat(stage_descriptor).st_dev,
            os.fstat(stage_descriptor).st_ino,
        )
        payload_descriptor = os.open(
            "payload",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=stage_descriptor,
        )
        payload_identity = (
            os.fstat(payload_descriptor).st_dev,
            os.fstat(payload_descriptor).st_ino,
        )
        os.close(payload_descriptor)
        os.rename(
            stage_name,
            moved_name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        os.mkdir(stage_name, 0o700, dir_fd=parent_descriptor)
        replacement = self.root / stage_name / "sentinel"
        replacement.write_text("preserve", encoding="utf-8")
        try:
            _cleanup_staging_directory(
                parent_descriptor,
                stage_name=stage_name,
                stage_descriptor=stage_descriptor,
                stage_identity=stage_identity,
                payload_identity=payload_identity,
            )
            self.assertEqual("preserve", replacement.read_text(encoding="utf-8"))
            self.assertFalse((self.root / moved_name / "payload").exists())
        finally:
            os.close(stage_descriptor)
            os.close(parent_descriptor)

    def test_fails_closed_on_missing_duplicate_unknown_trend_and_namespace_ambiguity(self) -> None:
        with self.assertRaisesRegex(TileReviewCompileError, "不存在"):
            self._compile(
                self.root / "missing-file-output.jsonl",
                main_path=self.root / "missing-review" / "sheet-0001.jsonl",
            )

        missing_dir = self.root / "missing-review"
        missing_dir.mkdir()
        missing_path = missing_dir / "sheet-0001.jsonl"
        missing_rows = copy.deepcopy(self.main_reviews[:-1])
        self._write_jsonl(missing_path, missing_rows)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[missing_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "精确覆盖"):
            self._compile(self.root / "missing.jsonl", main_path=missing_path)

        duplicate_dir = self.root / "duplicate-review"
        duplicate_dir.mkdir()
        duplicate_path = duplicate_dir / "sheet-0001.jsonl"
        duplicate_rows = copy.deepcopy(self.main_reviews)
        duplicate_rows.append(copy.deepcopy(duplicate_rows[0]))
        self._write_jsonl(duplicate_path, duplicate_rows)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[duplicate_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "重复"):
            self._compile(self.root / "duplicate.jsonl", main_path=duplicate_path)

        bad_trend = copy.deepcopy(self.main_reviews)
        bad_trend[0]["trend_cues"] = ["trend-not-pinned"]
        self._write_jsonl(self.main_review_path, bad_trend)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "trend key 越界"):
            self._compile(self.root / "trend.jsonl")
        self._write_jsonl(self.main_review_path, self.main_reviews)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )

        bad_material = copy.deepcopy(self.main_reviews)
        bad_material[0]["material_evidence"][0]["classification"] = "metal"
        self._write_jsonl(self.main_review_path, bad_material)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "material.*classification"):
            self._compile(self.root / "material.jsonl")
        self._write_jsonl(self.main_review_path, self.main_reviews)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )

        with self.assertRaisesRegex(TileReviewCompileError, "跨源同名 sheet 歧义"):
            self._compile(self.root / "ambiguous.jsonl", unqualified_main=True)

    def test_relevance_conflict_and_unreadable_semantics_fail_closed(self) -> None:
        conflicting = copy.deepcopy(self.main_reviews)
        conflicting[1]["summer28_relevance"] = "supporting"
        self._write_jsonl(self.main_review_path, conflicting)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "跨tile.*不一致"):
            self._compile(self.root / "conflict.jsonl")

        unreadable_semantics = copy.deepcopy(self.main_reviews)
        unreadable_semantics[2]["category_observation"] = "不可读但被填入语义"
        self._write_jsonl(self.main_review_path, unreadable_semantics)
        self._write_review_binding(
            self.main_binding_path,
            namespace="main",
            sheet_manifest=self.main_manifest,
            review_paths=[self.main_review_path],
        )
        with self.assertRaisesRegex(TileReviewCompileError, "空语义占位"):
            self._compile(self.root / "unreadable.jsonl")

    def test_rejects_batch_template_drift_and_directory_extras(self) -> None:
        original_manifest = self.batch_manifest.read_bytes()
        manifest = json.loads(original_manifest)
        template = self.batch_dir / manifest["batches"][0]["file"]
        original_template = template.read_bytes()
        template.write_bytes(original_template + b" ")
        with self.assertRaisesRegex(TileReviewCompileError, "SHA-256 漂移"):
            self._compile(self.root / "template-drift.jsonl")
        template.write_bytes(original_template)

        semantic_drift = json.loads(original_template)
        semantic_drift["sheet_entity_refs"] = []
        semantic_payload = json.dumps(
            semantic_drift,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ).encode("utf-8") + b"\n"
        template.write_bytes(semantic_payload)
        manifest["batches"][0]["sha256"] = hashlib.sha256(
            semantic_payload
        ).hexdigest()
        manifest["batches"][0]["sheet_entity_ref_count"] = 0
        self.batch_manifest.write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(TileReviewCompileError, "精确覆盖"):
            self._compile(self.root / "template-semantic-drift.jsonl")
        template.write_bytes(original_template)
        self.batch_manifest.write_bytes(original_manifest)

        extra = self.main_review_dir / "notes.txt"
        extra.write_text("not a review", encoding="utf-8")
        with self.assertRaisesRegex(TileReviewCompileError, "非预期文件"):
            self._compile(self.root / "directory-extra.jsonl", use_directories=True)

    def test_rejects_double_format_and_does_not_overwrite_output(self) -> None:
        duplicate_format = self.main_review_dir / "sheet-0001.tsv"
        self._write_safety_tsv(duplicate_format)
        with self.assertRaisesRegex(TileReviewCompileError, "双格式"):
            self._compile(self.root / "double-format.jsonl", use_directories=True)
        duplicate_format.unlink()

        output = self.root / "existing.jsonl"
        output.write_text("preserve", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            self._compile(output)
        self.assertEqual("preserve", output.read_text(encoding="utf-8"))
        self.assertEqual([], list(self.root.glob(".tile-review-staging-*")))

        victim = self.root / "victim.txt"
        victim.write_text("do-not-touch", encoding="utf-8")
        symlink_output = self.root / "existing-symlink.jsonl"
        symlink_output.symlink_to(victim)
        with self.assertRaises(FileExistsError):
            self._compile(symlink_output)
        self.assertTrue(symlink_output.is_symlink())
        self.assertEqual("do-not-touch", victim.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
