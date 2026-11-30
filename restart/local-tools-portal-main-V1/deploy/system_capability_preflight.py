#!/usr/bin/env python3
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from reportlab.pdfgen import canvas


REQUIRED_COMMANDS = ("git", "pdfinfo", "pdftoppm", "pdftotext", "tesseract")
REQUIRED_TESSERACT_LANGUAGES = ("eng", "chi_sim")


def run_checked(command: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "未知错误").strip().splitlines()[-1]
        raise RuntimeError(f"系统能力命令失败：{Path(command[0]).name}（{detail[:200]}）")
    return completed


def check_system_capabilities() -> None:
    resolved: dict[str, str] = {}
    for command in REQUIRED_COMMANDS:
        path = shutil.which(command)
        if not path:
            raise RuntimeError(f"缺少必需系统命令：{command}")
        resolved[command] = path

    languages = {
        line.strip()
        for line in run_checked([resolved["tesseract"], "--list-langs"]).stdout.splitlines()
        if line.strip()
    }
    missing_languages = sorted(set(REQUIRED_TESSERACT_LANGUAGES) - languages)
    if missing_languages:
        raise RuntimeError("Tesseract 缺少语言包：" + ", ".join(missing_languages))

    # The server gate runs the repository's deployment-scope tests in a
    # temporary Git repository.  Check this before the expensive full suite so
    # a freshly provisioned server fails with one actionable dependency error.
    run_checked([resolved["git"], "--version"])

    with tempfile.TemporaryDirectory(prefix="portal-system-preflight-") as tmpdir:
        root = Path(tmpdir)
        pdf_path = root / "probe.pdf"
        pdf_canvas = canvas.Canvas(str(pdf_path), pagesize=(320, 160))
        pdf_canvas.drawString(30, 90, "Portal system capability preflight")
        pdf_canvas.save()

        run_checked([resolved["pdfinfo"], str(pdf_path)])
        text_path = root / "probe.txt"
        run_checked([resolved["pdftotext"], str(pdf_path), str(text_path)])
        if "Portal system capability preflight" not in text_path.read_text(
            encoding="utf-8", errors="replace"
        ):
            raise RuntimeError("pdftotext 实转结果不完整")

        image_prefix = root / "probe-page"
        run_checked(
            [
                resolved["pdftoppm"],
                "-f",
                "1",
                "-l",
                "1",
                "-singlefile",
                "-png",
                "-r",
                "120",
                str(pdf_path),
                str(image_prefix),
            ]
        )
        image_path = image_prefix.with_suffix(".png")
        if not image_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("pdftoppm 未生成有效 PNG")
        run_checked(
            [
                resolved["tesseract"],
                # On macOS /tmp is a symlink to /private/tmp. Homebrew's
                # Leptonica can reject that symlinked input path under env -i.
                os.fspath(image_path.resolve()),
                "stdout",
                "-l",
                "eng",
                "--psm",
                "6",
            ],
            timeout=45,
        )


def main() -> int:
    check_system_capabilities()
    print(
        "system_capability_preflight=OK "
        f"commands={len(REQUIRED_COMMANDS)} languages=eng,chi_sim"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
