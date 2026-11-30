from __future__ import annotations

import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import NameObject, NumberObject

from portal_tools.packaging_approval import pdf_metadata


class PackagingApprovalPdfMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        pdf_metadata.clear_pdf_metadata_cache()

    def tearDown(self) -> None:
        pdf_metadata.clear_pdf_metadata_cache()

    def test_one_pdfinfo_call_reads_page_count_and_page_size_then_hits_memory_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "design.pdf"
            source_path.write_bytes(b"%PDF-1.4\nmetadata-test")
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=(
                    "Pages:           3\n"
                    "Page    2 size:  300 x 400 pts\n"
                    "Page    2 MediaBox:  0.00 0.00 612.00 792.00\n"
                ),
                stderr="",
            )
            with (
                patch.object(pdf_metadata.shutil, "which", return_value="/usr/bin/pdfinfo"),
                patch.object(pdf_metadata.subprocess, "run", return_value=completed) as run_process,
                patch.object(pdf_metadata, "_pypdf_metadata") as pypdf_fallback,
            ):
                first = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=2)
                second = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=2)

        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        self.assertEqual(first.page_count, 3)
        self.assertEqual(first.page_number, 2)
        self.assertEqual(first.page_size_points, (612.0, 792.0))
        self.assertEqual(first.provider, "pdfinfo")
        run_process.assert_called_once()
        self.assertEqual(run_process.call_args.args[0][1:6], ["-box", "-f", "2", "-l", "2"])
        pypdf_fallback.assert_not_called()

    def test_pypdf_fallback_is_used_when_pdfinfo_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "design.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            writer.add_blank_page(width=300, height=400)
            with source_path.open("wb") as output:
                writer.write(output)
            with (
                patch.object(pdf_metadata.shutil, "which", return_value=None),
                patch.object(pdf_metadata.subprocess, "run") as run_process,
            ):
                metadata = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=999)

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata.page_count, 2)
        self.assertEqual(metadata.page_number, 2)
        self.assertEqual(metadata.page_size_points, (300.0, 400.0))
        self.assertEqual(metadata.provider, "pypdf")
        run_process.assert_not_called()

    def test_out_of_range_page_is_retried_once_with_pdfinfo_and_clamped(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "design.pdf"
            source_path.write_bytes(b"%PDF-1.4\nmetadata-range")
            out_of_range = subprocess.CompletedProcess(
                args=[],
                returncode=99,
                stdout="",
                stderr="the first page (999) can not be after the last page (2)",
            )
            resolved = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=(
                    "Pages:           2\n"
                    "Page    2 size:  150 x 200 pts\n"
                    "Page    2 MediaBox:  -10.00 -20.00 290.00 380.00\n"
                ),
                stderr="",
            )
            with (
                patch.object(pdf_metadata.shutil, "which", return_value="/usr/bin/pdfinfo"),
                patch.object(pdf_metadata.subprocess, "run", side_effect=[out_of_range, resolved]) as run_process,
                patch.object(pdf_metadata, "_pypdf_metadata") as pypdf_fallback,
            ):
                metadata = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=999)

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata.page_count, 2)
        self.assertEqual(metadata.page_number, 2)
        self.assertEqual(metadata.page_size_points, (300.0, 400.0))
        self.assertEqual(metadata.provider, "pdfinfo")
        self.assertEqual(run_process.call_count, 2)
        pypdf_fallback.assert_not_called()

    def test_failed_metadata_is_not_cached_and_can_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "broken.pdf"
            source_path.write_bytes(b"%PDF-1.4\nbroken")
            completed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="broken")
            with (
                patch.object(pdf_metadata.shutil, "which", return_value="/usr/bin/pdfinfo"),
                patch.object(pdf_metadata.subprocess, "run", return_value=completed) as run_process,
                patch.object(pdf_metadata, "_pypdf_metadata", return_value=None) as pypdf_fallback,
            ):
                first = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=1)
                second = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=1)

        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(run_process.call_count, 2)
        pypdf_fallback.assert_not_called()

    def test_pdfinfo_timeout_does_not_start_unbounded_in_process_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "slow.pdf"
            source_path.write_bytes(b"%PDF-1.4\nslow")
            with (
                patch.object(pdf_metadata.shutil, "which", return_value="/usr/bin/pdfinfo"),
                patch.object(
                    pdf_metadata.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(["pdfinfo"], timeout=1),
                ) as run_process,
                patch.object(pdf_metadata, "_pypdf_metadata") as pypdf_fallback,
            ):
                metadata = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=1, timeout=1)

        self.assertIsNone(metadata)
        run_process.assert_called_once()
        pypdf_fallback.assert_not_called()

    def test_pypdf_page_size_uses_media_box_even_when_crop_box_differs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "user-unit.pdf"
            writer = PdfWriter()
            page = writer.add_blank_page(width=100, height=200)
            page[NameObject("/UserUnit")] = NumberObject(2)
            page[NameObject("/Rotate")] = NumberObject(90)
            page.cropbox.upper_right = (50, 80)
            with source_path.open("wb") as output:
                writer.write(output)
            with patch.object(pdf_metadata.shutil, "which", return_value=None):
                metadata = pdf_metadata.read_pdf_page_metadata(source_path, requested_page=1)

        self.assertIsNotNone(metadata)
        self.assertEqual(metadata.page_size_points, (100.0, 200.0))
        self.assertEqual(metadata.provider, "pypdf")

    def test_concurrent_same_source_miss_runs_one_provider_probe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="packaging-pdf-metadata-") as temp_dir:
            source_path = Path(temp_dir) / "design.pdf"
            source_path.write_bytes(b"%PDF-1.4\nmetadata-concurrency")
            probe_started = threading.Event()
            release_probe = threading.Event()
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=(
                    "Pages:           1\n"
                    "Page    1 size:  300 x 400 pts\n"
                    "Page    1 MediaBox:  0.00 0.00 612.00 792.00\n"
                ),
                stderr="",
            )

            def probe(*_args, **_kwargs):
                probe_started.set()
                if not release_probe.wait(timeout=5):
                    raise RuntimeError("metadata probe release timed out")
                return completed

            with (
                patch.object(pdf_metadata.shutil, "which", return_value="/usr/bin/pdfinfo"),
                patch.object(pdf_metadata.subprocess, "run", side_effect=probe) as run_process,
            ):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(pdf_metadata.read_pdf_page_metadata, source_path, requested_page=1)
                    self.assertTrue(probe_started.wait(timeout=5))
                    second = executor.submit(pdf_metadata.read_pdf_page_metadata, source_path, requested_page=1)
                    release_probe.set()
                    first_metadata = first.result(timeout=5)
                    second_metadata = second.result(timeout=5)

        self.assertEqual(first_metadata, second_metadata)
        run_process.assert_called_once()


if __name__ == "__main__":
    unittest.main()
