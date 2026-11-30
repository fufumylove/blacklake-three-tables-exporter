from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from scripts.build_product_material_manifest import (
    InventoryError,
    _image_metadata_from_image,
    build_manifest,
)


REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _image(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (320, 240)) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path.read_bytes()


def _pptx(
    path: Path,
    image_content: bytes,
    *,
    external_link: bool = False,
    media_name: str = "image1.png",
) -> None:
    presentation = (
        f'<p:presentation xmlns:p="{P_NS}" xmlns:r="{R_NS}">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
        "</p:presentation>"
    )
    presentation_rels = (
        f'<Relationships xmlns="{REL_NS}">'
        '<Relationship Id="rId1" Type="slide" Target="slides/slide1.xml"/>'
        "</Relationships>"
    )
    slide = (
        f'<p:sld xmlns:p="{P_NS}" xmlns:a="{A_NS}">'
        "<p:cSld><a:t>Lunch bag trend</a:t></p:cSld>"
        "</p:sld>"
    )
    external = (
        '<Relationship Id="rId9" Type="hyperlink" Target="https://example.invalid/x" '
        'TargetMode="External"/>'
        if external_link
        else ""
    )
    slide_rels = (
        f'<Relationships xmlns="{REL_NS}">'
        f'<Relationship Id="rId2" Type="image" Target="../media/{media_name}"/>'
        f"{external}</Relationships>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", presentation_rels)
        archive.writestr("ppt/slides/slide1.xml", slide)
        archive.writestr("ppt/slides/_rels/slide1.xml.rels", slide_rels)
        archive.writestr(f"ppt/media/{media_name}", image_content)


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ProductMaterialManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_manifest_is_deterministic_and_ignores_macos_noise(self) -> None:
        source = self.root / "source"
        output = self.root / "output"
        _image(source / "王文昭整理" / "王文昭-杯子" / "杯子.png", (20, 30, 40))
        (source / ".DS_Store").write_bytes(b"ignored")
        (source / "._杯子.png").write_bytes(b"ignored")
        (source / "__MACOSX").mkdir()
        (source / "__MACOSX" / "junk").write_bytes(b"ignored")

        first = build_manifest(source, output)
        first_bytes = {path.name: path.read_bytes() for path in output.iterdir()}
        second = build_manifest(source, output)
        second_bytes = {path.name: path.read_bytes() for path in output.iterdir()}

        self.assertEqual(first, second)
        self.assertEqual(first_bytes, second_bytes)
        self.assertEqual(
            set(first_bytes),
            {
                "duplicate_groups.jsonl",
                "inventory_summary.json",
                "ppt_media.jsonl",
                "source_files.jsonl",
            },
        )
        self.assertEqual(first["ignored_entry_count"], 3)
        [row] = _jsonl(output / "source_files.jsonl")
        self.assertEqual(row["relative_path"], "王文昭整理/王文昭-杯子/杯子.png")
        self.assertEqual(row["source_level_1"], "王文昭整理")
        self.assertEqual(row["source_level_2"], "王文昭-杯子")
        self.assertEqual(
            row["image"],
            {
                "format": "PNG",
                "frame_count": 1,
                "height": 240,
                "large_image_candidate": False,
                "width": 320,
            },
        )
        self.assertTrue(row["source_file_id"].startswith("sf_"))

    def test_duplicate_groups_cover_loose_ppt_and_cross(self) -> None:
        source = self.root / "source"
        output = self.root / "output"
        content = _image(source / "one.png", (100, 110, 120))
        (source / "two.png").write_bytes(content)
        _pptx(source / "a.pptx", content)
        _pptx(source / "b.pptx", content)

        build_manifest(source, output)
        [group] = _jsonl(output / "duplicate_groups.jsonl")

        self.assertEqual(group["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(group["duplicate_types"], ["loose-loose", "ppt-ppt", "cross"])
        self.assertEqual(group["loose_count"], 2)
        self.assertEqual(group["ppt_count"], 2)
        self.assertEqual(group["occurrence_count"], 4)
        summary = json.loads((output / "inventory_summary.json").read_text())
        self.assertEqual(
            summary["duplicate_group_counts"],
            {"cross": 1, "loose-loose": 1, "ppt-ppt": 1},
        )

    def test_ppt_media_relationship_text_dimensions_and_external_link_guard(self) -> None:
        source = self.root / "source"
        output = self.root / "output"
        image_path = self.root / "seed.png"
        content = _image(image_path, (1, 2, 3), size=(80, 60))
        _pptx(source / "朱栋儿" / "Bag.pptx", content, external_link=True)

        build_manifest(source, output)
        [source_row] = _jsonl(output / "source_files.jsonl")
        [media] = _jsonl(output / "ppt_media.jsonl")

        self.assertEqual(source_row["pptx"]["slide_count"], 1)
        self.assertEqual(source_row["pptx"]["external_relationship_count"], 1)
        self.assertEqual(source_row["pptx"]["slides"][0]["text"], "Lunch bag trend")
        self.assertEqual(media["deck_rel_path"], "朱栋儿/Bag.pptx")
        self.assertEqual(media["slide_number"], 1)
        self.assertEqual(media["source_rel"], "ppt/media/image1.png")
        self.assertEqual(media["relationship_id"], "rId2")
        self.assertEqual(media["image"]["width"], 80)
        self.assertEqual(media["image"]["height"], 60)
        self.assertIs(media["tiny"], True)
        self.assertIs(media["decorative_candidate"], True)
        self.assertNotIn("example.invalid", json.dumps(media))

    def test_corrupt_files_are_recorded_without_stopping_inventory(self) -> None:
        source = self.root / "source"
        output = self.root / "output"
        source.mkdir()
        (source / "broken.png").write_bytes(b"not an image")
        (source / "broken.pptx").write_bytes(b"not a zip")
        (source / "broken.pdf").write_bytes(b"not a pdf")
        _image(source / "valid.png", (9, 8, 7))

        summary = build_manifest(source, output)
        rows = {row["relative_path"]: row for row in _jsonl(output / "source_files.jsonl")}

        self.assertEqual(summary["source_files"]["total_count"], 4)
        self.assertEqual(summary["source_files"]["error_count"], 3)
        self.assertIsNone(rows["valid.png"]["error"])
        self.assertIsNotNone(rows["broken.png"]["error"])
        self.assertIsNotNone(rows["broken.pptx"]["error"])
        self.assertIsNotNone(rows["broken.pdf"]["error"])

    def test_invalid_embedded_image_error_is_deterministic(self) -> None:
        source = self.root / "source"
        output = self.root / "output"
        _pptx(source / "vector.pptx", b"<svg></svg>", media_name="image1.svg")

        build_manifest(source, output)
        first = (output / "ppt_media.jsonl").read_bytes()
        build_manifest(source, output)
        second = (output / "ppt_media.jsonl").read_bytes()
        [row] = _jsonl(output / "ppt_media.jsonl")

        self.assertEqual(first, second)
        self.assertEqual(row["image_error"]["code"], "invalid_embedded_image")
        self.assertIn("0xADDR", row["image_error"]["message"])

    def test_large_image_candidate_uses_explicit_forty_megapixel_gate(self) -> None:
        below = SimpleNamespace(size=(8_000, 5_000), format="PNG", n_frames=1)
        above = SimpleNamespace(size=(8_000, 6_000), format="PNG", n_frames=1)

        self.assertIs(_image_metadata_from_image(below)["large_image_candidate"], False)
        self.assertIs(_image_metadata_from_image(above)["large_image_candidate"], True)

    def test_output_path_inside_source_is_rejected_before_writing(self) -> None:
        source = self.root / "source"
        source.mkdir()
        output = source / "generated" / "manifest"

        with self.assertRaisesRegex(InventoryError, "must_not_be_inside"):
            build_manifest(source, output)

        self.assertFalse(output.exists())

    def test_unsafe_pptx_member_is_an_error_not_an_extraction(self) -> None:
        source = self.root / "source"
        output = self.root / "output"
        source.mkdir()
        archive_path = source / "unsafe.pptx"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("../escaped.png", b"no")

        summary = build_manifest(source, output)
        [row] = _jsonl(output / "source_files.jsonl")

        self.assertEqual(summary["source_files"]["error_count"], 1)
        self.assertEqual(row["error"]["code"], "InventoryError")
        self.assertIn("unsafe_pptx_member", row["error"]["message"])
        self.assertFalse((self.root / "escaped.png").exists())


if __name__ == "__main__":
    unittest.main()
