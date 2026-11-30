from __future__ import annotations

import hashlib
import io
import json
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import scripts.build_manual_review_batch_templates as module
from scripts.build_manual_review_batch_templates import (
    BatchTemplateBuildError,
    OUTPUT_SCHEMA,
    build_batch_templates,
)


class ManualReviewBatchTemplatesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.library_path = self.root / "library_manifest.jsonl"
        self.image_path = self.root / "image_manifest.jsonl"
        self.sheet_path = self.root / "sheet_manifest.jsonl"
        self.library_rows, self.image_rows, self.sheet_rows = self._fixture_rows()
        self._write_inputs()

    @staticmethod
    def _category(name: str) -> dict[str, object]:
        return {
            "category_id": 9,
            "category_name": name,
            "category_source": "legacy-import",
            "confidence": 0.4,
            "reference_only": True,
        }

    @staticmethod
    def _description(name: str, *, candidate: bool = False) -> dict[str, object]:
        value: dict[str, object] = {
            "reference_only": True,
            "search_profile": {"structured": {"old": "never-copy"}},
        }
        if candidate:
            value["tags"] = [{"tag_value": "OLD-TAG-MUST-NOT-ENTER-ANNOTATION"}]
        else:
            value.update(
                {
                    "name_zh": name,
                    "name_en": f"EN-{name}",
                    "material": "OLD-RECORDED-MATERIAL",
                }
            )
        return value

    def _library_row(
        self,
        *,
        kind: str,
        entity_id: str,
        lifecycle: str,
        visual_status: str,
        asset_ids: list[str],
        header_ok_count: int,
    ) -> dict[str, object]:
        return {
            "schema_version": "summer28-library-freeze-v1",
            "entity_kind": kind,
            "entity_id": entity_id,
            "eligible_state": "active",
            "lifecycle": lifecycle,
            "visual_status": visual_status,
            "image_asset_ids": asset_ids,
            "image_count": len(asset_ids),
            "header_parse_ok_count": header_ok_count,
            "existing_category": self._category(f"OLD-CATEGORY-{entity_id}"),
            "existing_description": self._description(
                f"OLD-NAME-{entity_id}", candidate=kind == "candidate"
            ),
        }

    @staticmethod
    def _image_row(
        *,
        kind: str,
        entity_id: str,
        asset_id: str,
        lifecycle: str,
        digest: str,
        status: str = "ok",
        safety_flag: str = "",
        sort_order: int = 0,
    ) -> dict[str, object]:
        return {
            "schema_version": "summer28-image-freeze-v1",
            "entity_kind": kind,
            "entity_id": entity_id,
            "asset_id": asset_id,
            "asset_type": "image",
            "lifecycle": lifecycle,
            "sort_order": sort_order,
            "stored_relpath": f"assets/{kind}-{entity_id}-{asset_id}.png",
            "actual": {
                "sha256": digest,
                "header_parse_status": status,
                "safety_flag": safety_flag,
            },
        }

    @staticmethod
    def _normalized_kind(kind: str) -> str:
        return "candidate_item" if kind == "candidate" else kind

    def _linked_asset(self, image: dict[str, object]) -> dict[str, object]:
        actual = image["actual"]
        assert isinstance(actual, dict)
        kind = self._normalized_kind(str(image["entity_kind"]))
        asset_key = f"{kind}:{image['entity_id']}:{image['asset_id']}"
        status = str(actual["header_parse_status"])
        return {
            "asset_key": asset_key,
            "entity_kind": kind,
            "entity_id": image["entity_id"],
            "asset_id": image["asset_id"],
            "content_sha256": actual["sha256"],
            "header_parse_status": status,
            "safety_flag": actual["safety_flag"],
            "reviewable": status != "unreadable",
        }

    def _sheet_row(
        self,
        *,
        sheet_index: int,
        cell_index: int,
        images: list[dict[str, object]],
    ) -> dict[str, object]:
        linked = [self._linked_asset(image) for image in images]
        primary = linked[0]
        status = str(primary["header_parse_status"])
        safety_flag = str(primary["safety_flag"])
        render_status = (
            "unreadable"
            if status == "unreadable"
            else "safe_thumbnail"
            if safety_flag
            else "rendered"
        )
        return {
            "schema_version": 1,
            "asset_key": primary["asset_key"],
            "primary_asset_key": primary["asset_key"],
            "asset_keys": [row["asset_key"] for row in linked],
            "linked_count": len(linked),
            "linked_assets": linked,
            "content_sha256": primary["content_sha256"],
            "header_parse_status": status,
            "safety_flag": safety_flag,
            "render_status": render_status,
            "reviewable": status != "unreadable",
            "sheet_file": f"sheet-{sheet_index:04d}.png",
            "sheet_index": sheet_index,
            "cell_index": cell_index,
            "row": (cell_index - 1) // 6 + 1,
            "column": (cell_index - 1) % 6 + 1,
            "sheet_sha256": f"{sheet_index:x}" * 64,
        }

    def _fixture_rows(
        self,
    ) -> tuple[
        list[dict[str, object]],
        list[dict[str, object]],
        list[dict[str, object]],
    ]:
        library = [
            self._library_row(
                kind="candidate",
                entity_id="c-1",
                lifecycle="candidate",
                visual_status="header_parse_ok",
                asset_ids=["11", "12"],
                header_ok_count=2,
            ),
            self._library_row(
                kind="product",
                entity_id="p-1",
                lifecycle="sampling",
                visual_status="header_parse_ok",
                asset_ids=["21"],
                header_ok_count=1,
            ),
            self._library_row(
                kind="product",
                entity_id="p-2",
                lifecycle="shipped",
                visual_status="no_image",
                asset_ids=[],
                header_ok_count=0,
            ),
            self._library_row(
                kind="product",
                entity_id="p-3",
                lifecycle="shipped",
                visual_status="header_unreadable",
                asset_ids=["31"],
                header_ok_count=0,
            ),
            self._library_row(
                kind="product",
                entity_id="p-4",
                lifecycle="shipped",
                visual_status="partial_header_parse",
                asset_ids=["41", "42"],
                header_ok_count=1,
            ),
        ]
        images = [
            self._image_row(
                kind="candidate",
                entity_id="c-1",
                asset_id="11",
                lifecycle="candidate",
                digest="a" * 64,
            ),
            self._image_row(
                kind="candidate",
                entity_id="c-1",
                asset_id="12",
                lifecycle="candidate",
                digest="b" * 64,
                sort_order=1,
            ),
            self._image_row(
                kind="product",
                entity_id="p-1",
                asset_id="21",
                lifecycle="sampling",
                digest="a" * 64,
            ),
            self._image_row(
                kind="product",
                entity_id="p-3",
                asset_id="31",
                lifecycle="shipped",
                digest="c" * 64,
                status="unreadable",
            ),
            self._image_row(
                kind="product",
                entity_id="p-4",
                asset_id="41",
                lifecycle="shipped",
                digest="d" * 64,
            ),
            self._image_row(
                kind="product",
                entity_id="p-4",
                asset_id="42",
                lifecycle="shipped",
                digest="c" * 64,
                status="unreadable",
                sort_order=1,
            ),
        ]
        sheets = [
            self._sheet_row(sheet_index=1, cell_index=1, images=[images[0], images[2]]),
            self._sheet_row(sheet_index=2, cell_index=1, images=[images[1]]),
            self._sheet_row(sheet_index=2, cell_index=2, images=[images[3], images[5]]),
            self._sheet_row(sheet_index=3, cell_index=1, images=[images[4]]),
        ]
        return library, images, sheets

    @staticmethod
    def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
        path.write_text(
            "".join(
                json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                for row in rows
            ),
            encoding="utf-8",
        )

    def _write_inputs(self) -> None:
        self._write_jsonl(self.library_path, self.library_rows)
        self._write_jsonl(self.image_path, self.image_rows)
        self._write_jsonl(self.sheet_path, self.sheet_rows)

    @staticmethod
    def _load_json(path: Path) -> dict[str, object]:
        return json.loads(path.read_text(encoding="utf-8"))

    def _assert_no_output_or_staging(self, output: Path) -> None:
        self.assertFalse(output.exists())
        self.assertEqual([], list(output.parent.glob(f".{output.name}.staging-*")))

    def _build(self, output: Path) -> dict[str, object]:
        return build_batch_templates(
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            sheet_manifest_path=self.sheet_path,
            output_dir=output,
        )

    def test_builds_sheet_and_special_batches_with_global_entity_merge(self) -> None:
        output = self.root / "batches"
        summary = self._build(output)

        self.assertEqual(5, summary["entity_total"])
        self.assertEqual(6, summary["asset_total"])
        self.assertEqual(3, summary["sheet_total"])
        self.assertEqual(5, summary["batch_total"])
        expected_files = {
            "sheet-0001.annotation-template.json",
            "sheet-0002.annotation-template.json",
            "sheet-0003.annotation-template.json",
            "special-no-image.annotation-template.json",
            "special-unreadable.annotation-template.json",
            "batch_manifest.json",
        }
        self.assertEqual(expected_files, {path.name for path in output.iterdir()})
        self.assertEqual(0o700, stat.S_IMODE(output.stat().st_mode))
        self.assertTrue(
            all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in output.iterdir())
        )
        batch_manifest = self._load_json(output / "batch_manifest.json")
        self.assertEqual(
            hashlib.sha256(self.library_path.read_bytes()).hexdigest(),
            batch_manifest["source_manifests"]["library_manifest"]["sha256"],
        )
        for batch_ref in batch_manifest["batches"]:
            self.assertEqual(
                hashlib.sha256((output / batch_ref["file"]).read_bytes()).hexdigest(),
                batch_ref["sha256"],
            )

        batches = {
            path.name: self._load_json(path)
            for path in output.glob("*.annotation-template.json")
        }
        annotations: list[dict[str, object]] = []
        for batch in batches.values():
            self.assertEqual(OUTPUT_SCHEMA, batch["schema_version"])
            annotations.extend(batch["entity_annotations"])
        identities = [
            (row["identity"]["entity_kind"], row["identity"]["entity_id"])
            for row in annotations
        ]
        self.assertEqual(5, len(identities))
        self.assertEqual(5, len(set(identities)))

        sheet_one = batches["sheet-0001.annotation-template.json"]
        candidate = next(
            row
            for row in sheet_one["entity_annotations"]
            if row["identity"]["entity_id"] == "c-1"
        )
        self.assertEqual("candidate_item", candidate["identity"]["entity_kind"])
        self.assertTrue(candidate["cross_sheet"])
        self.assertEqual(
            ["sheet-0001.png", "sheet-0002.png"],
            candidate["referenced_sheet_files"],
        )
        self.assertEqual(2, len(candidate["asset_refs"]))
        sheet_two_refs = batches["sheet-0002.annotation-template.json"][
            "sheet_entity_refs"
        ]
        candidate_ref = next(row for row in sheet_two_refs if row["entity_id"] == "c-1")
        self.assertEqual("sheet:0001", candidate_ref["home_batch_id"])

        self.assertEqual(
            [], batches["sheet-0003.annotation-template.json"]["entity_annotations"]
        )
        sheet_three_ref = batches["sheet-0003.annotation-template.json"][
            "sheet_entity_refs"
        ][0]
        self.assertEqual("special:unreadable", sheet_three_ref["home_batch_id"])

        no_image = batches["special-no-image.annotation-template.json"][
            "entity_annotations"
        ][0]
        self.assertEqual("p-2", no_image["identity"]["entity_id"])
        self.assertEqual([], no_image["asset_refs"])
        self.assertEqual([], no_image["annotation"]["asset_reviews"])

        unreadable_batch = batches["special-unreadable.annotation-template.json"]
        partial = next(
            row
            for row in unreadable_batch["entity_annotations"]
            if row["identity"]["entity_id"] == "p-4"
        )
        statuses = {
            row["asset_key"]: row["status"]
            for row in partial["annotation"]["asset_reviews"]
        }
        self.assertEqual("", statuses["product:p-4:41"])
        self.assertEqual("unreadable", statuses["product:p-4:42"])
        self.assertEqual("", partial["annotation"]["review_state"])

    def test_annotation_fields_are_empty_and_legacy_values_are_isolated(self) -> None:
        output = self.root / "legacy-isolation"
        self._build(output)
        sheet_one = self._load_json(output / "sheet-0001.annotation-template.json")
        product = next(
            row
            for row in sheet_one["entity_annotations"]
            if row["identity"]["entity_id"] == "p-1"
        )
        annotation = product["annotation"]
        self.assertEqual("", annotation["review_state"])
        self.assertEqual("unassessed", annotation["summer28_relevance"])
        self.assertFalse(annotation["legacy_context_used"])
        self.assertEqual([], annotation["trend_cues"])
        self.assertEqual([], annotation["evidence"])
        self.assertEqual([], annotation["uncertainties"])
        self.assertEqual(
            {
                "colors",
                "material_evidence",
                "forms",
                "surfaces",
                "patterns",
                "crafts",
                "scenes",
            },
            set(annotation["visual_observations"]),
        )
        self.assertTrue(
            all(value == [] for value in annotation["visual_observations"].values())
        )
        annotation_text = json.dumps(annotation, ensure_ascii=False)
        self.assertNotIn("OLD-CATEGORY", annotation_text)
        self.assertNotIn("OLD-NAME", annotation_text)
        self.assertNotIn("OLD-RECORDED-MATERIAL", annotation_text)
        self.assertNotIn("selected", annotation_text)
        self.assertNotIn("rejected", annotation_text)
        all_annotation_text = json.dumps(
            [row["annotation"] for row in sheet_one["entity_annotations"]],
            ensure_ascii=False,
        )
        self.assertNotIn("OLD-TAG-MUST-NOT-ENTER-ANNOTATION", all_annotation_text)
        legacy_text = json.dumps(product["legacy_context"], ensure_ascii=False)
        self.assertIn("OLD-CATEGORY-p-1", legacy_text)
        self.assertIn("OLD-NAME-p-1", legacy_text)
        self.assertIn("OLD-RECORDED-MATERIAL", legacy_text)
        self.assertNotIn("OLD-TAG-MUST-NOT-ENTER-ANNOTATION", legacy_text)

    def test_output_is_deterministic_for_identical_inputs(self) -> None:
        first = self.root / "deterministic-a"
        second = self.root / "deterministic-b"
        first_summary = self._build(first)
        second_summary = self._build(second)

        self.assertEqual(first_summary, second_summary)
        self.assertEqual(
            sorted(path.name for path in first.iterdir()),
            sorted(path.name for path in second.iterdir()),
        )
        for path in first.iterdir():
            self.assertEqual(path.read_bytes(), (second / path.name).read_bytes())

    def test_single_plural_manifest_api_preserves_legacy_output(self) -> None:
        legacy_output = self.root / "legacy-single-api"
        plural_output = self.root / "plural-single-api"
        legacy_summary = self._build(legacy_output)
        plural_summary = build_batch_templates(
            library_manifest_path=self.library_path,
            image_manifest_path=self.image_path,
            sheet_manifest_paths=[self.sheet_path],
            output_dir=plural_output,
        )

        self.assertEqual(legacy_summary, plural_summary)
        self.assertEqual(
            sorted(path.name for path in legacy_output.iterdir()),
            sorted(path.name for path in plural_output.iterdir()),
        )
        for path in legacy_output.iterdir():
            self.assertEqual(path.read_bytes(), (plural_output / path.name).read_bytes())
        batch_manifest = self._load_json(plural_output / "batch_manifest.json")
        self.assertIn("sheet_manifest", batch_manifest["source_manifests"])
        self.assertNotIn("sheet_manifests", batch_manifest["source_manifests"])
        self.assertNotIn("sheet_manifest_total", batch_manifest)
        sheet_batch = self._load_json(
            plural_output / "sheet-0001.annotation-template.json"
        )
        self.assertNotIn("sheet_manifest_id", sheet_batch["sheet"])
        self.assertNotIn("sheet_ref_id", sheet_batch["sheet"])
        self.assertNotIn(
            "referenced_sheet_ids", sheet_batch["entity_annotations"][0]
        )

    def test_cli_merges_repeated_sheet_manifests_with_source_namespaces(self) -> None:
        main_manifest = self.root / "main-sheet-manifest.jsonl"
        safety_manifest = self.root / "safety-sheet-manifest.jsonl"
        self._write_jsonl(main_manifest, self.sheet_rows[:3])
        safety_row = dict(self.sheet_rows[3])
        safety_row.update(
            {
                "sheet_file": "sheet-0001.png",
                "sheet_index": 1,
                "cell_index": 1,
                "row": 1,
                "column": 1,
                "sheet_sha256": "f" * 64,
            }
        )
        self._write_jsonl(safety_manifest, [safety_row])
        output = self.root / "multi-contact-inputs"

        with redirect_stdout(io.StringIO()):
            exit_code = module.main(
                [
                    "--library-manifest",
                    str(self.library_path),
                    "--image-manifest",
                    str(self.image_path),
                    "--sheet-manifest",
                    str(main_manifest),
                    "--sheet-manifest",
                    str(safety_manifest),
                    "--output-dir",
                    str(output),
                ]
            )

        self.assertEqual(0, exit_code)
        batch_manifest = self._load_json(output / "batch_manifest.json")
        self.assertEqual(2, batch_manifest["sheet_manifest_total"])
        self.assertEqual(3, batch_manifest["sheet_total"])
        self.assertEqual(
            2, len(batch_manifest["source_manifests"]["sheet_manifests"])
        )
        source_ids = [
            row["sheet_manifest_id"]
            for row in batch_manifest["source_manifests"]["sheet_manifests"]
        ]
        self.assertEqual(2, len(set(source_ids)))
        self.assertTrue(
            (output / f"{source_ids[0]}-sheet-0001.annotation-template.json").is_file()
        )
        self.assertTrue(
            (output / f"{source_ids[1]}-sheet-0001.annotation-template.json").is_file()
        )
        special = self._load_json(
            output / "special-unreadable.annotation-template.json"
        )
        partial = next(
            row
            for row in special["entity_annotations"]
            if row["identity"]["entity_id"] == "p-4"
        )
        self.assertEqual(
            [
                f"{source_ids[0]}:sheet-0002.png",
                f"{source_ids[1]}:sheet-0001.png",
            ],
            partial["referenced_sheet_ids"],
        )

    def test_rejects_cross_manifest_duplicate_asset_and_same_source_sheet_conflict(
        self,
    ) -> None:
        first = self.root / "cross-first.jsonl"
        second = self.root / "cross-second.jsonl"
        self._write_jsonl(first, self.sheet_rows)
        repeated_asset = dict(self.sheet_rows[0])
        repeated_asset["sheet_sha256"] = "e" * 64
        self._write_jsonl(second, [repeated_asset])
        duplicate_asset_output = self.root / "cross-duplicate-asset"

        with self.assertRaisesRegex(BatchTemplateBuildError, "asset 未知或重复"):
            build_batch_templates(
                library_manifest_path=self.library_path,
                image_manifest_path=self.image_path,
                sheet_manifest_paths=[first, second],
                output_dir=duplicate_asset_output,
            )
        self._assert_no_output_or_staging(duplicate_asset_output)

        conflicting_sheet = dict(self.sheet_rows[1])
        conflicting_sheet.update(
            {
                "sheet_file": "sheet-0001.png",
                "sheet_index": 1,
                "cell_index": 2,
                "row": 1,
                "column": 2,
            }
        )
        self._write_jsonl(first, [self.sheet_rows[0], conflicting_sheet])
        conflicting_sheet_output = self.root / "same-source-conflicting-sheet"
        with self.assertRaisesRegex(BatchTemplateBuildError, "sheet metadata 不一致"):
            build_batch_templates(
                library_manifest_path=self.library_path,
                image_manifest_path=self.image_path,
                sheet_manifest_paths=[first],
                output_dir=conflicting_sheet_output,
            )
        self._assert_no_output_or_staging(conflicting_sheet_output)

    def test_rejects_incomplete_contact_asset_coverage(self) -> None:
        self.sheet_rows.pop()
        self._write_inputs()
        output = self.root / "missing-contact"

        with self.assertRaisesRegex(BatchTemplateBuildError, "逐 asset 精确覆盖"):
            self._build(output)
        self._assert_no_output_or_staging(output)

    def test_rejects_duplicate_image_asset(self) -> None:
        self.image_rows.append(dict(self.image_rows[0]))
        self._write_inputs()
        output = self.root / "duplicate-image"

        with self.assertRaisesRegex(BatchTemplateBuildError, "image asset 重复"):
            self._build(output)
        self._assert_no_output_or_staging(output)

    def test_rejects_traversal_and_symlink_manifest(self) -> None:
        self.image_rows[0]["stored_relpath"] = "../escape.png"
        self._write_inputs()
        traversal_output = self.root / "traversal"
        with self.assertRaisesRegex(BatchTemplateBuildError, "路径越界"):
            self._build(traversal_output)
        self._assert_no_output_or_staging(traversal_output)

        self.image_rows, self.sheet_rows = self._fixture_rows()[1:]
        self._write_inputs()
        linked_library = self.root / "linked-library.jsonl"
        linked_library.symlink_to(self.library_path.name)
        symlink_output = self.root / "symlink"
        with self.assertRaisesRegex(BatchTemplateBuildError, "非符号链接普通文件"):
            build_batch_templates(
                library_manifest_path=linked_library,
                image_manifest_path=self.image_path,
                sheet_manifest_path=self.sheet_path,
                output_dir=symlink_output,
            )
        self._assert_no_output_or_staging(symlink_output)

    def test_existing_output_is_unchanged(self) -> None:
        output = self.root / "existing"
        output.mkdir()
        sentinel = output / "sentinel"
        sentinel.write_text("keep", encoding="utf-8")

        with self.assertRaisesRegex(BatchTemplateBuildError, "尚不存在"):
            self._build(output)
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))

    def test_write_failure_removes_staging_and_target(self) -> None:
        output = self.root / "write-failure"
        original_write = module._write_private_file
        calls = 0

        def fail_second(path: Path, payload: bytes) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected write failure")
            original_write(path, payload)

        with mock.patch.object(module, "_write_private_file", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "injected write failure"):
                self._build(output)
        self._assert_no_output_or_staging(output)


if __name__ == "__main__":
    unittest.main()
