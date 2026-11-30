from __future__ import annotations

import io
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

from processors.label_splitter import (
    build_label_index,
    build_label_split_pdf_bytes,
    resolve_label_selection,
)
from processors.translation import _build_translation_overlay_pdf_bytes


def _write_text_pdf(path: Path, page_lines: list[str]) -> None:
    document = canvas.Canvas(str(path), pagesize=(300, 300))
    for line in page_lines:
        document.drawString(20, 250, line)
        document.showPage()
    document.save()


class PdfDependencyCompatibilityTests(unittest.TestCase):
    def test_label_splitter_extracts_and_writes_only_the_selected_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_dir = Path(tmpdir)
            source_path = pdf_dir / "labels.pdf"
            _write_text_pdf(
                source_path,
                [
                    "1234567 ABCD-123 Order Keycode Pack Size 2 X 4 Label No 1",
                    "1234567 EFGH-456 Order Keycode Pack Size 1 X 2 Label No 2",
                ],
            )

            index_data = build_label_index(pdf_dir)
            selection = resolve_label_selection(index_data, "ABCD-123")
            output = build_label_split_pdf_bytes(pdf_dir, index_data, selection)
            reader = PdfReader(io.BytesIO(output))

            self.assertEqual(index_data["matched_pages"], 2)
            self.assertEqual(selection["keycode"], "ABCD-123")
            self.assertEqual(len(reader.pages), 1)
            page_text = reader.pages[0].extract_text() or ""
            self.assertIn("ABCD-123", page_text)
            self.assertNotIn("EFGH-456", page_text)

    def test_translation_overlay_merges_into_source_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "source.pdf"
            _write_text_pdf(source_path, ["Original source text"])
            # The compatibility contract is the pypdf merge/write/read path,
            # not the operating system's optional CJK font inventory. Use a
            # ReportLab built-in font so this regression runs identically on
            # macOS and the Linux staging host.
            with patch("processors.translation._register_pdf_font", return_value="Helvetica"):
                overlay = _build_translation_overlay_pdf_bytes(
                    [
                        {
                            "page_no": 1,
                            "width": 300.0,
                            "height": 300.0,
                            "blocks": [
                                {
                                    "text": "Original source text",
                                    "translated_text": "Translated content",
                                    "x0": 20.0,
                                    "x1": 160.0,
                                    "top": 30.0,
                                    "bottom": 55.0,
                                    "size": 10.0,
                                }
                            ],
                        }
                    ],
                    source_name=source_path.name,
                )

            source_reader = PdfReader(str(source_path))
            overlay_reader = PdfReader(io.BytesIO(overlay))
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    message=r"Calling `PageObject\.replace_contents\(\)`.*",
                    category=DeprecationWarning,
                )
                source_reader.pages[0].merge_page(overlay_reader.pages[0])
            writer = PdfWriter()
            writer.add_page(source_reader.pages[0])
            output = io.BytesIO()
            writer.write(output)

            merged_reader = PdfReader(io.BytesIO(output.getvalue()))
            self.assertEqual(len(merged_reader.pages), 1)
            self.assertIn(
                "Translated content",
                merged_reader.pages[0].extract_text() or "",
            )

    def test_empty_password_aes_pdf_decrypts_with_crypto_backend(self) -> None:
        encrypted = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.encrypt(
            user_password="",
            owner_password="owner-password",
            algorithm="AES-256",
        )
        writer.write(encrypted)

        reader = PdfReader(io.BytesIO(encrypted.getvalue()))
        self.assertTrue(reader.is_encrypted)
        self.assertTrue(reader.decrypt(""))
        self.assertEqual(len(reader.pages), 1)


if __name__ == "__main__":
    unittest.main()
