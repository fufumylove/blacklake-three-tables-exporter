from __future__ import annotations

import hashlib
import io
import json
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from PIL import Image

from scripts.build_manual_review_contact_sheets import (
    ContactSheetBuildError,
    FieldMapping,
    SHEET_HEIGHT,
    SHEET_WIDTH,
    build_contact_sheets,
    main,
)


class ManualReviewContactSheetsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.asset_root = self.root / "assets"
        self.asset_root.mkdir()

    @staticmethod
    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _make_image(
        self,
        relative_path: str,
        *,
        color: tuple[int, int, int] = (40, 90, 140),
        size: tuple[int, int] = (80, 60),
    ) -> str:
        target = self.asset_root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color).save(target, format="PNG")
        return self._sha256(target)

    @staticmethod
    def _record(
        *,
        entity_kind: str,
        entity_id: str,
        asset_id: str,
        review_path: str,
        digest: str,
    ) -> dict[str, object]:
        return {
            "asset_key": f"{entity_kind}:{entity_id}:{asset_id}",
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "asset_id": asset_id,
            "review_path": review_path,
            "actual_sha256": digest,
        }

    @staticmethod
    def _freeze_record(
        *,
        entity_kind: str,
        entity_id: str,
        asset_id: str,
        stored_relpath: str,
        digest: str,
        header_parse_status: str = "ok",
        safety_flag: str = "",
    ) -> dict[str, object]:
        return {
            "schema_version": "summer28-image-freeze-v1",
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "asset_id": asset_id,
            "stored_relpath": stored_relpath,
            "actual": {
                "sha256": digest,
                "header_parse_status": header_parse_status,
                "safety_flag": safety_flag,
            },
        }

    def _write_jsonl(
        self, name: str, rows: list[dict[str, object]]
    ) -> Path:
        path = self.root / name
        path.write_text(
            "".join(
                json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                for row in rows
            ),
            encoding="utf-8",
        )
        return path

    @staticmethod
    def _manifest_rows(output_dir: Path) -> list[dict[str, object]]:
        return [
            json.loads(line)
            for line in (output_dir / "sheet_manifest.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]

    def _assert_no_output_or_staging(self, output_dir: Path) -> None:
        self.assertFalse(output_dir.exists())
        self.assertEqual(
            [],
            list(output_dir.parent.glob(f".{output_dir.name}.staging-*")),
        )

    def test_build_is_deterministic_sorted_six_by_five_and_private(self) -> None:
        rows: list[dict[str, object]] = []
        for index in range(31):
            asset_id = f"asset-{index:03d}"
            relative_path = f"set/{asset_id}.png"
            digest = self._make_image(
                relative_path,
                color=((index * 17) % 255, (index * 29) % 255, (index * 43) % 255),
                size=(50 + index, 40 + index),
            )
            rows.append(
                self._record(
                    entity_kind="product" if index % 2 == 0 else "candidate_item",
                    entity_id=f"entity-{index:03d}",
                    asset_id=asset_id,
                    review_path=relative_path,
                    digest=digest,
                )
            )

        first_manifest = self._write_jsonl("forward.jsonl", rows)
        second_manifest = self._write_jsonl("reverse.jsonl", list(reversed(rows)))
        first_output = self.root / "contact-a"
        second_output = self.root / "contact-b"

        first_summary = build_contact_sheets(
            manifest_path=first_manifest,
            asset_root=self.asset_root,
            output_dir=first_output,
        )
        second_summary = build_contact_sheets(
            manifest_path=second_manifest,
            asset_root=self.asset_root,
            output_dir=second_output,
        )

        self.assertEqual(first_summary, second_summary)
        self.assertEqual(31, first_summary["asset_total"])
        self.assertEqual(2, first_summary["sheet_total"])
        self.assertEqual(
            ["sheet-0001.png", "sheet-0002.png", "sheet_manifest.jsonl"],
            sorted(path.name for path in first_output.iterdir()),
        )
        for filename in ("sheet-0001.png", "sheet-0002.png"):
            with Image.open(first_output / filename) as sheet:
                self.assertEqual((SHEET_WIDTH, SHEET_HEIGHT), sheet.size)
        self.assertEqual(0o700, stat.S_IMODE(first_output.stat().st_mode))
        for first_path in first_output.iterdir():
            second_path = second_output / first_path.name
            self.assertEqual(first_path.read_bytes(), second_path.read_bytes())
            self.assertEqual(0o600, stat.S_IMODE(first_path.stat().st_mode))

        manifest_rows = self._manifest_rows(first_output)
        self.assertEqual(31, len(manifest_rows))
        self.assertEqual(
            sorted(row["asset_key"] for row in rows),
            [row["asset_key"] for row in manifest_rows],
        )
        self.assertEqual(list(range(1, 31)), [row["cell_index"] for row in manifest_rows[:30]])
        self.assertEqual(1, manifest_rows[30]["cell_index"])
        self.assertEqual(2, manifest_rows[30]["sheet_index"])
        self.assertEqual(
            {row["actual_sha256"] for row in rows},
            {row["content_sha256"] for row in manifest_rows},
        )

    def test_schema_v4_snapshot_is_auto_mapped_by_cli(self) -> None:
        digest = self._make_image("library/current.png")
        row = {
            "asset_key": "candidate_item:candidate-7:image-9",
            "entity_kind": "candidate_item",
            "entity_id": "candidate-7",
            "asset_id": "image-9",
            "asset_role": "primary",
            "original_name": "source.png",
            "stored_relpath": "library/current.png",
            "mimetype": "image/png",
            "sort_order": 0,
            "declared_size_bytes": 1,
            "actual_size_bytes": (self.asset_root / "library/current.png").stat().st_size,
            "declared_sha256": None,
            "content_sha256": digest,
            "file_status": "available",
        }
        snapshot = self.root / "snapshot.json"
        snapshot.write_text(
            json.dumps({"schema_version": 4, "image_manifest": [row]}),
            encoding="utf-8",
        )
        output = self.root / "v4-contact"

        with redirect_stdout(io.StringIO()):
            exit_code = main(
                [
                    "--image-manifest",
                    str(snapshot),
                    "--asset-root",
                    str(self.asset_root),
                    "--output-dir",
                    str(output),
                    "--input-array-key",
                    "image_manifest",
                ]
            )

        self.assertEqual(0, exit_code)
        emitted = self._manifest_rows(output)
        self.assertEqual(1, len(emitted))
        self.assertEqual(row["asset_key"], emitted[0]["asset_key"])
        self.assertEqual(row["stored_relpath"], emitted[0]["stored_relpath"])
        self.assertEqual(row["content_sha256"], emitted[0]["content_sha256"])

    def test_freeze_schema_is_auto_mapped_without_ambiguous_fields(self) -> None:
        digest = self._make_image("freeze/candidate.png")
        row = self._freeze_record(
            entity_kind="candidate",
            entity_id="00089143-48a6-4348-8c2d-2f7254a61d16",
            asset_id="2439",
            stored_relpath="freeze/candidate.png",
            digest=digest,
        )
        manifest = self._write_jsonl("freeze.jsonl", [row])
        output = self.root / "freeze-contact"

        summary = build_contact_sheets(
            manifest_path=manifest,
            asset_root=self.asset_root,
            output_dir=output,
        )

        emitted = self._manifest_rows(output)[0]
        self.assertEqual("summer28-image-freeze-v1", summary["input_schema"])
        self.assertEqual("candidate_item", emitted["entity_kind"])
        self.assertEqual(
            "candidate_item:00089143-48a6-4348-8c2d-2f7254a61d16:2439",
            emitted["primary_asset_key"],
        )
        self.assertEqual(digest, emitted["content_sha256"])

        ambiguous = dict(row)
        ambiguous["content_sha256"] = digest
        ambiguous_manifest = self._write_jsonl("ambiguous.jsonl", [ambiguous])
        rejected = self.root / "ambiguous-contact"
        with self.assertRaisesRegex(ContactSheetBuildError, "schema 有歧义"):
            build_contact_sheets(
                manifest_path=ambiguous_manifest,
                asset_root=self.asset_root,
                output_dir=rejected,
            )
        self._assert_no_output_or_staging(rejected)

    def test_default_deduplicates_content_and_manifest_maps_every_asset(self) -> None:
        digest = self._make_image("duplicates/first.png")
        (self.asset_root / "duplicates/second.png").write_bytes(
            (self.asset_root / "duplicates/first.png").read_bytes()
        )
        rows = [
            self._record(
                entity_kind="product",
                entity_id="p-2",
                asset_id="a-2",
                review_path="duplicates/second.png",
                digest=digest,
            ),
            self._record(
                entity_kind="candidate_item",
                entity_id="c-1",
                asset_id="a-1",
                review_path="duplicates/first.png",
                digest=digest,
            ),
        ]
        manifest = self._write_jsonl("content-duplicates.jsonl", rows)
        deduplicated = self.root / "content-deduplicated"
        expanded = self.root / "content-expanded"

        summary = build_contact_sheets(
            manifest_path=manifest,
            asset_root=self.asset_root,
            output_dir=deduplicated,
        )
        expanded_summary = build_contact_sheets(
            manifest_path=manifest,
            asset_root=self.asset_root,
            output_dir=expanded,
            include_duplicates=True,
        )

        self.assertEqual(2, summary["asset_total"])
        self.assertEqual(1, summary["unique_content_total"])
        self.assertEqual(1, summary["tile_total"])
        self.assertEqual(1, summary["duplicate_asset_total"])
        tile = self._manifest_rows(deduplicated)[0]
        expected_keys = sorted(row["asset_key"] for row in rows)
        self.assertEqual(expected_keys[0], tile["primary_asset_key"])
        self.assertEqual(expected_keys, tile["asset_keys"])
        self.assertEqual(2, tile["linked_count"])
        self.assertEqual(
            expected_keys,
            [row["asset_key"] for row in tile["linked_assets"]],
        )
        self.assertEqual(2, expanded_summary["tile_total"])
        self.assertTrue(expanded_summary["include_duplicates"])
        expanded_rows = self._manifest_rows(expanded)
        self.assertEqual(2, len(expanded_rows))
        self.assertTrue(all(row["linked_count"] == 1 for row in expanded_rows))

    def test_deduplication_still_hashes_every_linked_asset(self) -> None:
        digest = self._make_image("dedupe-check/good.png")
        self._make_image("dedupe-check/drifted.png", color=(200, 10, 20))
        rows = [
            self._record(
                entity_kind="product",
                entity_id="p-1",
                asset_id="a-1",
                review_path="dedupe-check/good.png",
                digest=digest,
            ),
            self._record(
                entity_kind="product",
                entity_id="p-2",
                asset_id="a-2",
                review_path="dedupe-check/drifted.png",
                digest=digest,
            ),
        ]
        manifest = self._write_jsonl("dedupe-hash-all.jsonl", rows)
        output = self.root / "dedupe-hash-all-contact"

        with self.assertRaisesRegex(ContactSheetBuildError, "SHA-256 漂移"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=output,
            )
        self._assert_no_output_or_staging(output)

    def test_freeze_unreadable_requires_opt_in_and_is_not_reviewable(self) -> None:
        payload = b"x" * 74
        rows: list[dict[str, object]] = []
        digest = hashlib.sha256(payload).hexdigest()
        for entity_id in ("735", "736", "737"):
            relative_path = f"freeze/empty-{entity_id}.bin"
            source = self.asset_root / relative_path
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(payload)
            rows.append(
                self._freeze_record(
                    entity_kind="product",
                    entity_id=entity_id,
                    asset_id="1",
                    stored_relpath=relative_path,
                    digest=digest,
                    header_parse_status="unreadable",
                )
            )
        manifest = self._write_jsonl("freeze-unreadable.jsonl", rows)
        rejected = self.root / "unreadable-rejected"
        allowed = self.root / "unreadable-allowed"

        with self.assertRaisesRegex(ContactSheetBuildError, "allow-manifest-unreadable"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=rejected,
            )
        self._assert_no_output_or_staging(rejected)

        summary = build_contact_sheets(
            manifest_path=manifest,
            asset_root=self.asset_root,
            output_dir=allowed,
            allow_manifest_unreadable=True,
        )
        tile = self._manifest_rows(allowed)[0]
        self.assertEqual(3, summary["unreadable_asset_total"])
        self.assertEqual(1, summary["tile_total"])
        self.assertEqual("unreadable", tile["render_status"])
        self.assertFalse(tile["reviewable"])
        self.assertEqual(3, tile["linked_count"])
        self.assertTrue(
            all(not linked["reviewable"] for linked in tile["linked_assets"])
        )
        self.assertEqual("unreadable", tile["header_parse_status"])

        (self.asset_root / "freeze/empty-737.bin").write_bytes(b"changed")
        drifted = self.root / "unreadable-drifted"
        with self.assertRaisesRegex(ContactSheetBuildError, "SHA-256 漂移"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=drifted,
                allow_manifest_unreadable=True,
            )
        self._assert_no_output_or_staging(drifted)

    def test_safety_flag_requires_hashed_prebuilt_thumbnail(self) -> None:
        pillow_pixel_limit = Image.MAX_IMAGE_PIXELS
        source_digest = self._make_image("freeze/oversized-source.png", size=(90, 70))
        thumbnail_digest = self._make_image(
            "safe-thumbnails/product-349.png", color=(220, 40, 40), size=(40, 30)
        )
        row = self._freeze_record(
            entity_kind="product",
            entity_id="349",
            asset_id="7",
            stored_relpath="freeze/oversized-source.png",
            digest=source_digest,
            safety_flag="decompression_bomb_warning",
        )
        manifest = self._write_jsonl("freeze-safety.jsonl", [row])
        rejected = self.root / "safety-rejected"

        with self.assertRaisesRegex(ContactSheetBuildError, "safe-thumbnail-map"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=rejected,
            )
        self._assert_no_output_or_staging(rejected)

        asset_key = "product:349:7"
        thumbnail_map = self.root / "safe-thumbnail-map.json"
        thumbnail_map.write_text(
            json.dumps(
                {
                    asset_key: {
                        "thumbnail_relpath": "safe-thumbnails/product-349.png",
                        "thumbnail_sha256": thumbnail_digest,
                    }
                }
            ),
            encoding="utf-8",
        )
        output = self.root / "safety-contact"
        summary = build_contact_sheets(
            manifest_path=manifest,
            asset_root=self.asset_root,
            output_dir=output,
            safe_thumbnail_map_path=thumbnail_map,
        )
        tile = self._manifest_rows(output)[0]
        self.assertEqual(1, summary["safe_thumbnail_asset_total"])
        self.assertEqual("safe_thumbnail", tile["render_status"])
        self.assertTrue(tile["reviewable"])
        self.assertEqual(thumbnail_digest, tile["safe_thumbnail_sha256"])
        self.assertEqual(pillow_pixel_limit, Image.MAX_IMAGE_PIXELS)

        Image.new("RGB", (40, 30), (1, 1, 1)).save(
            self.asset_root / "safe-thumbnails/product-349.png", format="PNG"
        )
        drifted_output = self.root / "safety-thumbnail-drifted"
        with self.assertRaisesRegex(ContactSheetBuildError, "安全缩略图 SHA-256 漂移"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=drifted_output,
                safe_thumbnail_map_path=thumbnail_map,
            )
        self._assert_no_output_or_staging(drifted_output)

    def test_path_map_is_exact_and_preserves_manifest_path(self) -> None:
        digest = self._make_image("private-review/copy.png")
        row = {
            "asset_key": "product:p-1:a-1",
            "entity_kind": "product",
            "entity_id": "p-1",
            "asset_id": "a-1",
            "stored_relpath": "immutable/original.png",
            "content_sha256": digest,
            "file_status": "available",
        }
        snapshot = self.root / "snapshot-map.json"
        snapshot.write_text(json.dumps({"image_manifest": [row]}), encoding="utf-8")
        path_map = self.root / "path-map.json"
        path_map.write_text(
            json.dumps({row["asset_key"]: "private-review/copy.png"}),
            encoding="utf-8",
        )
        output = self.root / "mapped-contact"

        build_contact_sheets(
            manifest_path=snapshot,
            asset_root=self.asset_root,
            output_dir=output,
            input_array_key="image_manifest",
            field_mapping=FieldMapping(
                review_path="stored_relpath", actual_sha256="content_sha256"
            ),
            path_map_path=path_map,
        )

        emitted = self._manifest_rows(output)[0]
        self.assertEqual("immutable/original.png", emitted["stored_relpath"])
        self.assertEqual("private-review/copy.png", emitted["review_path"])

        path_map.write_text("{}", encoding="utf-8")
        rejected_output = self.root / "mapped-rejected"
        with self.assertRaisesRegex(ContactSheetBuildError, "精确覆盖"):
            build_contact_sheets(
                manifest_path=snapshot,
                asset_root=self.asset_root,
                output_dir=rejected_output,
                input_array_key="image_manifest",
                field_mapping=FieldMapping(
                    review_path="stored_relpath", actual_sha256="content_sha256"
                ),
                path_map_path=path_map,
            )
        self._assert_no_output_or_staging(rejected_output)

    def test_rejects_hash_drift_and_cleans_staging(self) -> None:
        expected = self._make_image("drift.png", color=(1, 2, 3))
        Image.new("RGB", (80, 60), (4, 5, 6)).save(
            self.asset_root / "drift.png", format="PNG"
        )
        manifest = self._write_jsonl(
            "drift.jsonl",
            [
                self._record(
                    entity_kind="product",
                    entity_id="p-1",
                    asset_id="a-1",
                    review_path="drift.png",
                    digest=expected,
                )
            ],
        )
        output = self.root / "drift-contact"

        with self.assertRaisesRegex(ContactSheetBuildError, "SHA-256 漂移"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=output,
            )
        self._assert_no_output_or_staging(output)

    def test_rejects_noncanonical_or_escaping_paths(self) -> None:
        digest = "0" * 64
        unsafe_paths = ["../escape.png", "/absolute.png", "a\\b.png", "a//b.png", "a/./b.png"]
        for index, unsafe_path in enumerate(unsafe_paths):
            with self.subTest(path=unsafe_path):
                manifest = self._write_jsonl(
                    f"unsafe-{index}.jsonl",
                    [
                        self._record(
                            entity_kind="product",
                            entity_id="p-1",
                            asset_id=f"a-{index}",
                            review_path=unsafe_path,
                            digest=digest,
                        )
                    ],
                )
                output = self.root / f"unsafe-contact-{index}"
                with self.assertRaisesRegex(ContactSheetBuildError, "越界或不规范"):
                    build_contact_sheets(
                        manifest_path=manifest,
                        asset_root=self.asset_root,
                        output_dir=output,
                    )
                self._assert_no_output_or_staging(output)

    def test_rejects_final_and_intermediate_symlinks(self) -> None:
        digest = self._make_image("real/image.png")
        (self.asset_root / "linked-file.png").symlink_to("real/image.png")
        (self.asset_root / "linked-dir").symlink_to("real", target_is_directory=True)
        for index, relative_path in enumerate(
            ("linked-file.png", "linked-dir/image.png")
        ):
            with self.subTest(path=relative_path):
                manifest = self._write_jsonl(
                    f"symlink-{index}.jsonl",
                    [
                        self._record(
                            entity_kind="product",
                            entity_id="p-1",
                            asset_id=f"a-{index}",
                            review_path=relative_path,
                            digest=digest,
                        )
                    ],
                )
                output = self.root / f"symlink-contact-{index}"
                with self.assertRaises(ContactSheetBuildError):
                    build_contact_sheets(
                        manifest_path=manifest,
                        asset_root=self.asset_root,
                        output_dir=output,
                    )
                self._assert_no_output_or_staging(output)

    def test_rejects_symlink_manifest(self) -> None:
        digest = self._make_image("source.png")
        real_manifest = self._write_jsonl(
            "real-manifest.jsonl",
            [
                self._record(
                    entity_kind="product",
                    entity_id="p-1",
                    asset_id="a-1",
                    review_path="source.png",
                    digest=digest,
                )
            ],
        )
        linked_manifest = self.root / "linked-manifest.jsonl"
        linked_manifest.symlink_to(real_manifest.name)
        output = self.root / "manifest-symlink-contact"

        with self.assertRaisesRegex(ContactSheetBuildError, "非符号链接普通文件"):
            build_contact_sheets(
                manifest_path=linked_manifest,
                asset_root=self.asset_root,
                output_dir=output,
            )
        self._assert_no_output_or_staging(output)

    def test_rejects_duplicate_asset(self) -> None:
        digest = self._make_image("duplicate.png")
        row = self._record(
            entity_kind="candidate_item",
            entity_id="candidate-1",
            asset_id="asset-1",
            review_path="duplicate.png",
            digest=digest,
        )
        manifest = self._write_jsonl("duplicate.jsonl", [row, dict(row)])
        output = self.root / "duplicate-contact"

        with self.assertRaisesRegex(ContactSheetBuildError, "重复 asset"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=output,
            )
        self._assert_no_output_or_staging(output)

    def test_failure_after_first_sheet_leaves_no_partial_output(self) -> None:
        rows: list[dict[str, object]] = []
        for index in range(30):
            relative_path = f"valid/{index:03d}.png"
            digest = self._make_image(relative_path)
            rows.append(
                self._record(
                    entity_kind="product",
                    entity_id=f"p-{index:03d}",
                    asset_id=f"a-{index:03d}",
                    review_path=relative_path,
                    digest=digest,
                )
            )
        corrupt_path = self.asset_root / "valid/zzz-corrupt.png"
        corrupt_path.write_bytes(b"not an image")
        rows.append(
            self._record(
                entity_kind="product",
                entity_id="zzz-product",
                asset_id="zzz-asset",
                review_path="valid/zzz-corrupt.png",
                digest=self._sha256(corrupt_path),
            )
        )
        manifest = self._write_jsonl("late-failure.jsonl", rows)
        output = self.root / "late-failure-contact"

        with self.assertRaisesRegex(ContactSheetBuildError, "Pillow"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=output,
            )
        self._assert_no_output_or_staging(output)

    def test_existing_output_is_rejected_without_modification(self) -> None:
        digest = self._make_image("existing.png")
        manifest = self._write_jsonl(
            "existing.jsonl",
            [
                self._record(
                    entity_kind="product",
                    entity_id="p-1",
                    asset_id="a-1",
                    review_path="existing.png",
                    digest=digest,
                )
            ],
        )
        output = self.root / "existing-contact"
        output.mkdir()
        sentinel = output / "sentinel"
        sentinel.write_text("keep", encoding="utf-8")

        with self.assertRaisesRegex(ContactSheetBuildError, "尚不存在"):
            build_contact_sheets(
                manifest_path=manifest,
                asset_root=self.asset_root,
                output_dir=output,
            )
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
