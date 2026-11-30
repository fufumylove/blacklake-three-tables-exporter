from __future__ import annotations

import unittest

from portal_tools.product_library.candidate_view_model import (
    _asset_source_view,
    _source_matches,
    _source_view,
)


class CandidateSourceAttributionTest(unittest.TestCase):
    def test_source_path_roots_are_presented_as_canonical_contacts(self) -> None:
        cases = (
            ("严总/BTSW25/Bento Box/B1.jpg", "B1.jpg", "严总"),
            ("王文昭整理/王文昭-杯子/570ml.jpg", "570ml.jpg", "王文昭"),
            ("夏柯杰-包型收集/bag.png", "bag.png", "夏柯杰"),
            (
                "李锟-过往样品合集.xlsx#xl/media/image1.png",
                "image1.png",
                "李锟",
            ),
        )
        for source_ref, original_name, expected_contact in cases:
            with self.subTest(source_ref=source_ref):
                view = _source_view(
                    {
                        "source_type": "loose",
                        "source_ref": source_ref,
                        "original_name": original_name,
                        "metadata": {},
                    }
                )
                self.assertEqual(view["contact_label"], expected_contact)
                self.assertEqual(view["display_name"], f"来源：{expected_contact}")
                self.assertIn(source_ref, view["tooltip"])

    def test_metadata_contact_wins_without_rewriting_exact_source_path(self) -> None:
        view = _source_view(
            {
                "source_type": "folder",
                "source_ref": "旧整理目录/item.png",
                "original_name": "item.png",
                "metadata": {
                    "owner": "王文昭",
                    "path": "旧整理目录/item.png",
                },
            }
        )
        self.assertEqual(view["display_name"], "来源：王文昭")
        self.assertEqual(view["path_label"], "旧整理目录/item.png")

    def test_qq_sheet_staging_root_is_labeled_without_guessing_a_person(self) -> None:
        source = {
            "source_type": "loose",
            "source_ref": "sources/K40-F28H1-sheet-BB08J2-D3-object-6266243996.png",
            "original_name": "K40-F28H1-sheet-BB08J2-D3-object-6266243996.png",
            "metadata": {
                "path": "sources/K40-F28H1-sheet-BB08J2-D3-object-6266243996.png",
                "source_item_id": "qqsheet:DVmt3aGR0SENqQk9a:BB08J2:D3:6266243996/primary",
            },
        }
        view = _source_view(source)
        self.assertEqual(view["display_name"], "来源：腾讯文档")
        self.assertIn("文档ID：DVmt3aGR0SENqQk9a", view["reference_label"])
        self.assertIn("工作表：BB08J2", view["reference_label"])
        self.assertIn("单元格：D3", view["reference_label"])
        self.assertTrue(_source_matches({"sources": [source]}, "腾讯文档"))
        self.assertTrue(_source_matches({"sources": [source]}, "K40 F28H1"))

    def test_generic_sources_root_is_not_assumed_to_be_a_qq_sheet(self) -> None:
        view = _source_view(
            {
                "source_type": "loose",
                "source_ref": "sources/new-import/image.png",
                "original_name": "image.png",
                "metadata": {"path": "sources/new-import/image.png"},
            }
        )
        self.assertEqual(view["display_name"], "来源：来源待确认")

    def test_document_member_is_preserved_in_the_reference(self) -> None:
        view = _source_view(
            {
                "source_type": "pptx",
                "source_ref": "严总/brief.pptx",
                "original_name": "image1.png",
                "metadata": {
                    "path": "严总/brief.pptx",
                    "member": "ppt/media/image1.png",
                },
            }
        )
        self.assertEqual(view["contact_label"], "严总")
        self.assertEqual(
            view["reference_label"],
            "严总/brief.pptx｜对象：ppt/media/image1.png",
        )

    def test_multiple_sources_without_a_sha_match_are_not_guessed_by_position(self) -> None:
        sources = [
            {"display_name": "来源：严总"},
            {"display_name": "来源：王未"},
        ]
        self.assertIsNone(
            _asset_source_view(
                "f" * 64,
                sources=sources,
                sources_by_sha={"a" * 64: sources[0], "b" * 64: sources[1]},
            )
        )

    def test_canonical_contact_is_searchable_when_stored_root_uses_an_alias(self) -> None:
        candidate = {
            "sources": [
                {
                    "source_type": "loose",
                    "source_ref": "王文昭整理/王文昭-包/image14.png",
                    "original_name": "image14.png",
                    "metadata": {},
                }
            ]
        }
        self.assertTrue(_source_matches(candidate, "王文昭"))
        self.assertFalse(_source_matches(candidate, "钱丹丹"))


if __name__ == "__main__":
    unittest.main()
