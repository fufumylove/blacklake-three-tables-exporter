from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from PIL import Image

from portal_tools.product_matcher.selection_report_store import (
    load_selection_report,
    write_selection_report,
)
from scripts.build_mixed_trend_selection_report import (
    MixedReportBuildError,
    build_report,
    write_package,
)


class BuildMixedTrendSelectionReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.reference_root = self.root / "source-references"
        self.reference_root.mkdir()
        self.db_path = self.root / "product-library.db"
        self.old_report_path = self.root / "old-report.json"
        self.recipe_path = self.root / "recipe.json"
        self.candidate_ids = [str(uuid.uuid4()) for _ in range(28)]
        self.source_ids = [f"qqsheet:sheet:tab:C{index}" for index in range(1, 11)]
        self._create_database()
        old_report = self._old_report()
        self.old_report_path.write_text(
            json.dumps(
                old_report,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        self.recipe_path.write_text(
            json.dumps(self._recipe(), ensure_ascii=False), encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _create_database(self) -> None:
        connection = sqlite3.connect(self.db_path)
        connection.executescript(
            """
            CREATE TABLE candidate_items (id TEXT PRIMARY KEY, status TEXT NOT NULL);
            CREATE TABLE candidate_sources (
                id INTEGER PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                metadata_json TEXT NOT NULL
            );
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                is_active INTEGER NOT NULL,
                lifecycle_status TEXT NOT NULL
            );
            """
        )
        connection.executemany(
            "INSERT INTO candidate_items(id, status) VALUES (?, 'active')",
            ((candidate_id,) for candidate_id in self.candidate_ids),
        )
        connection.executemany(
            "INSERT INTO candidate_sources(candidate_id, metadata_json) VALUES (?, ?)",
            (
                (
                    self.candidate_ids[18 + index],
                    json.dumps({"source_item_id": source_id}),
                )
                for index, source_id in enumerate(self.source_ids)
            ),
        )
        connection.executemany(
            "INSERT INTO products(id, is_active, lifecycle_status) VALUES (?, 1, ?)",
            (
                (product_id, "sampling" if product_id % 2 else "shipped")
                for product_id in range(1, 17)
            ),
        )
        connection.commit()
        connection.close()

    def _old_report(self) -> dict[str, object]:
        references = []
        for index in range(1, 7):
            comparison_id = f"comparison-{index}"
            path = self.reference_root / f"{comparison_id}.png"
            Image.new("RGB", (12 + index, 8 + index), (20 * index, 60, 90)).save(path)
            payload = path.read_bytes()
            references.append(
                {
                    "comparison_id": comparison_id,
                    "title": f"对照 {index}",
                    "summary": "已审核的趋势素材对照。",
                    "pages": [index],
                    "trend_keys": ["异形"],
                    "candidate_ids": [self.candidate_ids[index - 1]],
                    "reference": {
                        "filename": f"page-{index}.png",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "size_bytes": len(payload),
                        "width": 12 + index,
                        "height": 8 + index,
                    },
                }
            )
        return {
            "schema_version": 1,
            "report_id": "old-report",
            "title": "旧报告",
            "subtitle": "已审核",
            "summary": "旧候选报告。",
            "created_at": "2026-08-20T09:00:00+08:00",
            "selection_method": "manual_visual_review",
            "source_document": {
                "name": "trend.pdf",
                "sha256": "a" * 64,
                "page_count": 16,
            },
            "confirmed_signals": {
                "target_categories": ["杯子"],
                "colors": [],
                "materials": [],
                "forms": ["异形"],
                "patterns": [],
                "style_moods": [],
                "functional_features": [],
                "use_scenarios": [],
                "target_audiences": [],
                "negative_constraints": [],
                "evidence": [{"page": 1, "region": "整页", "signal": "异形"}],
                "confidence": 0.9,
                "uncertainties": [],
                "summary": "异形方向。",
            },
            "trend_filters": ["异形"],
            "items": [
                {
                    "candidate_id": candidate_id,
                    "position": f"C{index:02d}",
                    "priority": "A",
                    "display_label": f"原候选 {index}",
                    "category_hint": "杯子",
                    "evidence_pages": [1],
                    "trend_keys": ["异形"],
                    "tags": [],
                    "reasons": ["理由一。", "理由二。"],
                    "differences": ["规格待确认。"],
                }
                for index, candidate_id in enumerate(self.candidate_ids[:18], 1)
            ],
            "comparison_groups": references,
        }

    def _report_item(self, position: str) -> dict[str, object]:
        return {
            "position": position,
            "priority": "A",
            "display_label": f"推荐 {position}",
            "category_hint": "杯子",
            "evidence_pages": [1],
            "trend_keys": ["异形"],
            "tags": [],
            "reasons": ["理由一。", "理由二。"],
            "differences": ["规格待确认。"],
        }

    def _recipe(self) -> dict[str, object]:
        return {
            "source_report_id": "old-report",
            "expected_source_report_sha256": hashlib.sha256(
                self.old_report_path.read_bytes()
            ).hexdigest(),
            "report_id": "mixed-report",
            "title": "混排报告",
            "subtitle": "正式产品与候选素材",
            "summary": "严格由资料库实体构建。",
            "created_at": "2026-08-20T12:00:00+08:00",
            "trend_filters": ["异形"],
            "tencent_items": [
                {
                    "source_item_id": source_id,
                    **self._report_item(f"T{index:02d}"),
                }
                for index, source_id in enumerate(self.source_ids, 1)
            ],
            "product_items": [
                {"product_id": product_id, **self._report_item(f"P{product_id:02d}")}
                for product_id in range(1, 17)
            ],
            "comparison_item_positions": {
                f"comparison-{index}": [
                    f"C{index:02d}",
                    f"T{index:02d}",
                    f"P{index:02d}",
                ]
                for index in range(1, 7)
            },
        }

    def test_builds_deterministic_import_ready_mixed_package(self) -> None:
        report, manifest = build_report(
            old_report_path=self.old_report_path,
            recipe_path=self.recipe_path,
            product_db_path=self.db_path,
        )
        self.assertEqual(len(report["items"]), 44)
        self.assertEqual(
            [item["entity_kind"] for item in report["items"]].count("product"), 16
        )
        self.assertEqual(len(report["comparison_groups"]), 6)
        self.assertTrue(
            all(len(group["item_positions"]) <= 8 for group in report["comparison_groups"])
        )
        self.assertTrue(all(len(item["reasons"]) == 2 for item in report["items"]))
        self.assertTrue(all(item["differences"] for item in report["items"]))

        package = self.root / "package"
        final_manifest = write_package(
            report=report,
            manifest=manifest,
            source_reference_root=self.reference_root,
            output_dir=package,
        )
        first_payload = (package / "mixed-report.json").read_bytes()
        self.assertEqual(hashlib.sha256(first_payload).hexdigest(), final_manifest["report_sha256"])
        report_root = self.root / "installed-reports"
        saved = write_selection_report(
            report_root,
            json.loads(first_payload),
            reference_source_root=package / "references",
        )["report"]
        self.assertEqual(len(saved["items"]), 44)
        self.assertEqual(load_selection_report(report_root, "mixed-report")["sha256"], saved["sha256"])

        second_report, second_manifest = build_report(
            old_report_path=self.old_report_path,
            recipe_path=self.recipe_path,
            product_db_path=self.db_path,
        )
        second_package = self.root / "package-2"
        write_package(
            report=second_report,
            manifest=second_manifest,
            source_reference_root=self.reference_root,
            output_dir=second_package,
        )
        self.assertEqual(first_payload, (second_package / "mixed-report.json").read_bytes())
        self.assertEqual(
            (package / "manifest.json").read_bytes(),
            (second_package / "manifest.json").read_bytes(),
        )

    def test_missing_tencent_mapping_and_ineligible_product_fail_closed(self) -> None:
        recipe = self._recipe()
        recipe["tencent_items"][0]["source_item_id"] = "qqsheet:missing"
        missing_recipe = self.root / "missing-recipe.json"
        missing_recipe.write_text(json.dumps(recipe), encoding="utf-8")
        with self.assertRaisesRegex(MixedReportBuildError, "当前 0 个"):
            build_report(
                old_report_path=self.old_report_path,
                recipe_path=missing_recipe,
                product_db_path=self.db_path,
            )

        connection = sqlite3.connect(self.db_path)
        connection.execute("UPDATE products SET lifecycle_status = 'unknown' WHERE id = 1")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(MixedReportBuildError, "active sampling/shipped"):
            build_report(
                old_report_path=self.old_report_path,
                recipe_path=self.recipe_path,
                product_db_path=self.db_path,
            )


if __name__ == "__main__":
    unittest.main()
