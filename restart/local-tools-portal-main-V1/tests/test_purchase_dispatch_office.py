from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pypdf import PdfWriter

from deploy import office_pdf_preflight
from processors import purchase_dispatch


class PurchaseDispatchOfficeTests(unittest.TestCase):
    def _converter(self, directory: Path, name: str, body: str) -> Path:
        path = directory / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def _write_pdf(self, path: Path) -> None:
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        with path.open("wb") as handle:
            writer.write(handle)

    def test_probe_accepts_real_version_output_and_rejects_broken_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            good = self._converter(root, "good-office", "echo 'LibreOffice 9.9.9'; exit 0")
            broken = self._converter(root, "broken-office", "exit 127")

            self.assertTrue(purchase_dispatch.probe_office_converter(str(good))[0])
            usable, reason = purchase_dispatch.probe_office_converter(str(broken))

        self.assertFalse(usable)
        self.assertIn("退出码 127", reason)

    def test_probe_runs_from_the_converter_directory(self) -> None:
        completed = subprocess.CompletedProcess(
            ["office", "--headless", "--version"],
            0,
            "LibreOffice 9.9.9",
            "",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            converter = self._converter(Path(tmpdir), "office", "exit 0")
            with mock.patch.object(
                purchase_dispatch.subprocess,
                "run",
                return_value=completed,
            ) as run:
                self.assertTrue(purchase_dispatch.probe_office_converter(str(converter))[0])

        self.assertEqual(run.call_args.kwargs["cwd"], converter.resolve().parent)

    def test_probe_rejects_timeout_and_non_libreoffice_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            slow = self._converter(root, "slow-office", "sleep 2; echo 'LibreOffice 9.9.9'")
            unrelated = self._converter(root, "other-office", "echo 'Other Office'; exit 0")

            self.assertEqual(
                purchase_dispatch.probe_office_converter(str(slow), timeout_seconds=1),
                (False, "版本检查超时"),
            )
            self.assertFalse(purchase_dispatch.probe_office_converter(str(unrelated))[0])

    def test_candidates_are_probed_deduplicated_and_broken_candidates_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            good = self._converter(root, "libreoffice", "echo 'LibreOffice 9.9.9'")
            broken = self._converter(root, "soffice", "exit 127")

            def fake_which(name: str):
                return str(good if name == "libreoffice" else broken if name == "soffice" else "") or None

            with (
                mock.patch.dict(os.environ, {"PORTAL_OFFICE_CONVERTER": str(good)}),
                mock.patch.object(purchase_dispatch.shutil, "which", side_effect=fake_which),
                mock.patch.object(
                    purchase_dispatch,
                    "probe_office_converter",
                    side_effect=lambda candidate: (candidate == str(good.resolve()), "test"),
                ),
            ):
                candidates = purchase_dispatch.office_converter_candidates()

        self.assertEqual(candidates, [str(good.resolve())])

    def test_convert_tries_next_converter_and_requires_a_fresh_valid_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = root / "source.docx"
            source.write_bytes(b"source")
            expected = root / "source.pdf"
            calls: list[str] = []

            def fake_run(command, **_kwargs):
                calls.append(command[0])
                if command[0] == "first":
                    return subprocess.CompletedProcess(command, 1, "", "failed")
                self._write_pdf(expected)
                return subprocess.CompletedProcess(command, 0, "converted", "")

            with mock.patch.object(purchase_dispatch.subprocess, "run", side_effect=fake_run):
                result = purchase_dispatch.convert_office_file_to_pdf(
                    source,
                    root,
                    converters=["first", "second"],
                )

        self.assertEqual(result.name, "source.pdf")
        self.assertEqual(calls, ["first", "second"])

    def test_stale_pdf_is_deleted_and_cannot_fake_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = root / "source.xlsx"
            source.write_bytes(b"source")
            stale = root / "source.pdf"
            stale.write_bytes(b"%PDF-stale")
            completed = subprocess.CompletedProcess(["office"], 0, "", "")

            with mock.patch.object(purchase_dispatch.subprocess, "run", return_value=completed):
                with self.assertRaisesRegex(RuntimeError, "转 PDF 失败"):
                    purchase_dispatch.convert_office_file_to_pdf(
                        source,
                        root,
                        converters=["office"],
                    )

            self.assertFalse(stale.exists())

    def test_truncated_pdf_header_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "truncated.pdf"
            path.write_bytes(b"%PDF-1.7\ntruncated")
            self.assertFalse(purchase_dispatch._is_valid_pdf(path))

    def test_batch_fails_before_writing_outputs_when_no_converter_is_usable(self) -> None:
        group = purchase_dispatch.TlpGroup(
            tlp="TLP-1",
            inbound_no="IN-1",
            supplier_name="Supplier",
            rows=[],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            output_dir = root / "outputs"
            with (
                mock.patch.object(purchase_dispatch, "load_inbound_rows", return_value=[]),
                mock.patch.object(purchase_dispatch, "group_rows_by_tlp", return_value=([group], [])),
                mock.patch.object(purchase_dispatch, "office_converter_candidates", return_value=[]),
            ):
                with self.assertRaisesRegex(RuntimeError, "没有找到可启动"):
                    purchase_dispatch.generate_purchase_dispatch_files(
                        root / "inbound.xlsx",
                        root / "detail.xlsx",
                        root / "document.docx",
                        output_dir,
                    )
            self.assertFalse(output_dir.exists())

    def test_deploy_preflight_converts_both_seed_templates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            output_root = Path(tmpdir)
            converted: list[str] = []

            def fake_convert(source, _output_dir, *, converters):
                converted.append(source.name)
                result = output_root / f"{source.stem}.pdf"
                self._write_pdf(result)
                return result

            with (
                mock.patch.object(office_pdf_preflight, "office_converter_candidates", return_value=["office"]),
                mock.patch.object(office_pdf_preflight, "convert_office_file_to_pdf", side_effect=fake_convert),
            ):
                office_pdf_preflight.run_preflight()

        self.assertEqual(converted, ["进仓单模板.docx", "装车明细模板.xlsx"])


if __name__ == "__main__":
    unittest.main()
