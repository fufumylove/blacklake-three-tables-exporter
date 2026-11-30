from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.build_candidate_pool_manifest import (
    AUDIT_PATHS,
    CandidateManifestBuildError,
    SnapshotContract,
    build_candidate_pool_manifest,
    compute_manifest_id,
    write_candidate_pool_manifest,
)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


class CandidatePoolManifestBuilderTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.audit_root = self.root / "audit"
        self.audit_root.mkdir()
        self.source_manifest = self.root / "old-product-manifest.json"
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()

        self.wwz_sha = _sha("wwz")
        self.xkj_sha = _sha("xkj")
        self.zde_sha = _sha("zde")
        self.kikki_shas = {_sha("kikki-1"), _sha("kikki-2"), _sha("kikki-3")}
        self.kikki_family = "fixture-kikki-family"
        self.sizes = {
            self.wwz_sha: 101,
            self.xkj_sha: 102,
            self.zde_sha: 103,
            **{sha: 104 + index for index, sha in enumerate(sorted(self.kikki_shas))},
        }
        self.products = [
            self._old_product(
                self.wwz_sha,
                category="午餐包",
                source={"kind": "loose", "path": "王文昭整理/午餐包/look.png"},
            ),
            self._old_product(
                self.xkj_sha,
                category="包袋",
                source={"kind": "loose", "path": "夏柯杰-包型收集/bag/look.png"},
            ),
            self._old_product(
                self.zde_sha,
                category="杯子",
                source={
                    "kind": "pptx_member",
                    "path": "朱栋儿/Bottle.pptx",
                    "member": "ppt/media/image1.png",
                },
            ),
        ]
        for index, sha in enumerate(sorted(self.kikki_shas), 11):
            self.products.append(
                self._old_product(
                    sha,
                    category="午餐包",
                    source={
                        "kind": "pptx_member",
                        "path": "夏柯杰-包型收集/brief.pptx",
                        "member": f"ppt/media/image{index}.png",
                    },
                )
            )
        self._write_source_manifest(self.products)
        self._write_audits()
        self.contract = SnapshotContract(
            item_count=4,
            asset_count=6,
            total_asset_bytes=sum(self.sizes.values()),
            category_counts={"午餐包": 2, "包袋": 1, "杯子": 1},
            grouping_counts={"single": 3, "same_product_multiview": 1},
            source_kind_counts={"loose": 2, "pptx_member": 4},
            tag_count=4,
            numeric_category_confidence_count=2,
            null_category_confidence_count=2,
        )

    def _old_product(
        self, sha: str, *, category: str, source: dict[str, object]
    ) -> dict[str, object]:
        return {
            "source_item_id": f"product-{sha[:16]}",
            "keycode": f"SEL-{sha[:8].upper()}",
            "name_zh": f"不得保留的名称-{Path(str(source['path'])).name}",
            "stage": "candidate",
            "category": category,
            "assets": [
                {
                    "source_item_id": f"old-asset-{sha[:16]}",
                    "asset_type": "image",
                    "sha256": sha,
                    "size_bytes": self.sizes[sha],
                    "source": source,
                }
            ],
        }

    def _write_source_manifest(self, products: list[dict[str, object]]) -> None:
        self.source_manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "manifest_id": "legacy-id-is-not-reused",
                    "source_root": "资料库整理",
                    "metadata": {"synthetic_keycode": True},
                    "products": products,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def _write_jsonl(self, relative: str, rows: list[dict[str, object]]) -> None:
        path = self.audit_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                for row in rows
            ),
            encoding="utf-8",
        )

    def _write_audits(self) -> None:
        self._write_jsonl(
            AUDIT_PATHS["cross"],
            [
                {
                    "merge_candidate_id": "cross-wwz",
                    "status": "ready",
                    "content_sha256s": [self.wwz_sha],
                    "suggested_broad_category": "午餐包",
                    "category_basis": "visual_audit_suggestion_only",
                    "category_is_human_confirmed": False,
                    "input_candidate_refs": [
                        {"agent": "agent_wwz", "input_candidate_id": "wwz-1"}
                    ],
                },
                {
                    "merge_candidate_id": "cross-xkj",
                    "status": "ready",
                    "content_sha256s": [self.xkj_sha],
                    "suggested_broad_category": "包袋",
                    "category_basis": "visual_audit_suggestion_only",
                    "category_is_human_confirmed": False,
                    "input_candidate_refs": [
                        {"agent": "agent_xkj", "input_candidate_id": "xkj-group-1"}
                    ],
                },
            ],
        )
        self._write_jsonl(
            AUDIT_PATHS["xkj"],
            [
                {
                    "candidate_group_id": "xkj-group-1",
                    "member_source_candidate_ids": ["xkj-source-1"],
                    "suggested_category": "背包/双肩包",
                    "confidence": 0.9,
                    "manual_confirmation_required": False,
                }
            ],
        )
        self._write_jsonl(
            AUDIT_PATHS["wwz"],
            [
                {
                    "source_candidate_id": "wwz-1",
                    "suggested_category": "午餐包",
                    "category_confidence": "high",
                    "category_conflict": False,
                    "non_product": False,
                    "reliable_weak_attributes": {
                        "product_form": "保冷午餐包",
                        "visual_shape": "rectangular_soft_bag",
                        "visible_style": "character_or_graphic_pattern",
                    },
                }
            ],
        )
        self._write_jsonl(
            AUDIT_PATHS["zde"],
            [
                {
                    "candidate_group_id": "zde-1",
                    "category": "水瓶",
                    "category_confidence": 0.88,
                    "candidate_status": "candidate",
                    "needs_region_split": False,
                    "visual_review": {"reviewed": True, "evidence": "contact-sheet"},
                    "source_candidates": [{"media_sha256": self.zde_sha}],
                }
            ],
        )
        self._write_jsonl(
            AUDIT_PATHS["xkj_ppt"],
            [
                {
                    "ppt_media_id": f"ppt-{index}",
                    "sha256": sha,
                    "visual_classification": "standalone_product_media",
                    "asset_recommendation": "eligible_after_product_identity_confirmation",
                    "category_is_human_confirmed": False,
                    "suggested_broad_category": "午餐包",
                    "visual_family_id": self.kikki_family,
                }
                for index, sha in enumerate(sorted(self.kikki_shas), 1)
            ],
        )

    @staticmethod
    def _file_sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _build(self) -> dict[str, object]:
        expected_audits = {
            relative: self._file_sha(self.audit_root / relative)
            for relative in AUDIT_PATHS.values()
        }
        return build_candidate_pool_manifest(
            self.source_manifest,
            self.audit_root,
            expected_source_sha256=self._file_sha(self.source_manifest),
            expected_audit_sha256=expected_audits,
            contract=self.contract,
            kikki_sha256s=self.kikki_shas,
            kikki_visual_family_id=self.kikki_family,
        )

    def test_builds_image_first_manifest_with_exact_audit_provenance(self) -> None:
        manifest = self._build()

        self.assertEqual(manifest["manifest_id"], compute_manifest_id(manifest))
        self.assertEqual(len(manifest["items"]), 4)
        self.assertEqual(
            sum(len(item["assets"]) for item in manifest["items"]), 6
        )
        for item in manifest["items"]:
            self.assertEqual(
                set(item),
                {"source_item_id", "category", "grouping_kind", "tags", "assets"},
            )
            self.assertTrue(item["source_item_id"].startswith("candidate-"))
            self.assertEqual(item["category"]["source"], "ai")
            self.assertTrue(item["category"]["evidence"])
            self.assertFalse(
                {"keycode", "name", "name_zh", "name_en", "stage"} & set(item)
            )
            for values in item["tags"].values():
                self.assertTrue(all(value["source"] == "ai" for value in values))

        multiview = next(
            item
            for item in manifest["items"]
            if item["grouping_kind"] == "same_product_multiview"
        )
        self.assertEqual(len(multiview["assets"]), 3)
        self.assertEqual(multiview["category"]["confidence"], None)

        wwz = next(
            item
            for item in manifest["items"]
            if item["assets"][0]["sha256"] == self.wwz_sha
        )
        self.assertIsNone(wwz["category"]["confidence"])
        self.assertEqual(
            {key: [value["value"] for value in values] for key, values in wwz["tags"].items()},
            {
                "shape": ["rectangular_soft_bag"],
                "style": ["character_or_graphic_pattern"],
                "type": ["保冷午餐包"],
            },
        )
        self.assertNotIn("look.png", json.dumps(wwz["tags"], ensure_ascii=False))

        xkj = next(
            item
            for item in manifest["items"]
            if item["assets"][0]["sha256"] == self.xkj_sha
        )
        self.assertEqual(xkj["category"]["confidence"], 0.9)
        self.assertEqual(xkj["tags"]["type"][0]["value"], "背包/双肩包")
        self.assertEqual(xkj["tags"]["type"][0]["confidence"], 0.9)

    def test_rerun_is_deterministic_and_discards_formal_identity(self) -> None:
        first = self._build()
        rewritten = []
        for index, product in enumerate(reversed(self.products)):
            changed = json.loads(json.dumps(product, ensure_ascii=False))
            changed["keycode"] = f"CHANGED-{index}"
            changed["name_zh"] = f"changed formal name {index}"
            rewritten.append(changed)
        self._write_source_manifest(rewritten)
        for relative in AUDIT_PATHS.values():
            path = self.audit_root / relative
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
            path.write_text("\n".join(reversed(lines)) + "\n", encoding="utf-8")

        second = self._build()
        self.assertEqual(first, second)

        output = self.root / "candidate-manifest.json"
        # Server checks live on the data disk. The generator deliberately forbids
        # every output below production runtime, including isolated test folders.
        # Verify that boundary there; local checks still exercise repeated writes.
        if output.resolve().is_relative_to(Path("/var/lib/local-tools-portal")):
            with self.assertRaisesRegex(CandidateManifestBuildError, "正式工具站 runtime"):
                write_candidate_pool_manifest(first, output, repo_root=self.repo_root)
            self.assertFalse(output.exists())
            return
        written = write_candidate_pool_manifest(
            first, output, repo_root=self.repo_root
        )
        first_bytes = written.read_bytes()
        write_candidate_pool_manifest(second, output, repo_root=self.repo_root)
        self.assertEqual(written.read_bytes(), first_bytes)

    def test_pins_and_output_boundaries_fail_closed(self) -> None:
        with self.assertRaisesRegex(CandidateManifestBuildError, "已变化"):
            build_candidate_pool_manifest(
                self.source_manifest,
                self.audit_root,
                expected_source_sha256="0" * 64,
                expected_audit_sha256=None,
                contract=self.contract,
                kikki_sha256s=self.kikki_shas,
                kikki_visual_family_id=self.kikki_family,
            )

        manifest = self._build()
        repository_output = self.repo_root / "candidate.json"
        with self.assertRaisesRegex(CandidateManifestBuildError, "代码仓库"):
            write_candidate_pool_manifest(
                manifest, repository_output, repo_root=self.repo_root
            )
        self.assertFalse(repository_output.exists())
        with self.assertRaisesRegex(CandidateManifestBuildError, "绝对路径"):
            write_candidate_pool_manifest(
                manifest, Path("candidate.json"), repo_root=self.repo_root
            )


if __name__ == "__main__":
    unittest.main()
