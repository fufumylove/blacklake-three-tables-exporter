from __future__ import annotations

import shutil
import subprocess
import warnings
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pdfplumber
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
PDF_EXTENSIONS = {".pdf"}
OFFICE_EXTENSIONS = {".ppt", ".pptx", ".doc", ".docx", ".xls", ".xlsx"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | PDF_EXTENSIONS | OFFICE_EXTENSIONS
TREND_IMAGE_MAX_SIDE = 3200
TREND_IMAGE_MAX_DECODE_PIXELS = 40_000_000
PDF_RENDER_DPI = 144


class TrendDocumentError(ValueError):
    pass


@dataclass(frozen=True)
class PreparedTrendDocument:
    page_paths: tuple[Path, ...]
    page_texts: tuple[str, ...]
    page_count: int
    combined_text: str
    warnings: tuple[str, ...]


def validate_trend_file(path: Path, *, max_bytes: int, max_pages: int) -> None:
    resolved = path.resolve()
    if not resolved.is_file():
        raise TrendDocumentError("趋势文件不存在。")
    if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise TrendDocumentError("仅支持 PDF、常见图片、PPT/PPTX、Word 和 Excel 文件。")
    if resolved.stat().st_size > max(int(max_bytes), 1):
        raise TrendDocumentError(f"趋势文件超过 {max_bytes // (1024 * 1024)}MB 限制。")
    if max_pages < 1:
        raise TrendDocumentError("页面上限配置无效。")


def _run(command: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise TrendDocumentError(f"缺少文件转换组件：{command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TrendDocumentError("文件转换超时。") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise TrendDocumentError(f"文件转换失败：{detail[:500] or '无法读取文件'}") from exc


def _office_converter() -> str:
    converter = shutil.which("soffice") or shutil.which("libreoffice")
    if not converter:
        raise TrendDocumentError("缺少文件转换组件：LibreOffice/soffice")
    return converter


def _office_to_pdf(source: Path, work_dir: Path) -> Path:
    output_dir = work_dir / "office-pdf"
    profile_dir = work_dir / "libreoffice-profile"
    output_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)
    before = {path.resolve() for path in output_dir.glob("*.pdf")}
    profile_uri = "file://" + quote(str(profile_dir.resolve()))
    _run(
        [
            _office_converter(),
            "--headless",
            "--nologo",
            "--nodefault",
            "--nolockcheck",
            "--norestore",
            "--safe-mode",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(output_dir),
            str(source),
        ],
        timeout=600,
    )
    preferred = output_dir / f"{source.stem}.pdf"
    if preferred.is_file():
        return preferred
    created = [path for path in output_dir.glob("*.pdf") if path.resolve() not in before]
    if len(created) == 1:
        return created[0]
    raise TrendDocumentError("Office 文件未能转换为 PDF。")


def _pdf_page_count(path: Path, max_pages: int) -> int:
    try:
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:
                raise TrendDocumentError("PDF 已加密，无法解析。") from exc
        page_count = len(reader.pages)
        for index, page in enumerate(reader.pages):
            try:
                width_points = abs(float(page.mediabox.width))
                height_points = abs(float(page.mediabox.height))
            except Exception as exc:
                raise TrendDocumentError(f"PDF 第 {index + 1} 页尺寸无效。") from exc
            width_pixels = width_points * PDF_RENDER_DPI / 72.0
            height_pixels = height_points * PDF_RENDER_DPI / 72.0
            if (
                width_points <= 0
                or height_points <= 0
                or width_pixels * height_pixels > TREND_IMAGE_MAX_DECODE_PIXELS
            ):
                raise TrendDocumentError(
                    f"PDF 第 {index + 1} 页尺寸过大，无法安全渲染。"
                )
    except TrendDocumentError:
        raise
    except Exception as exc:
        raise TrendDocumentError("PDF 已损坏或无法读取。") from exc
    if page_count < 1:
        raise TrendDocumentError("文件不包含可分析页面。")
    if page_count > max_pages:
        raise TrendDocumentError(f"文件共 {page_count} 页，超过 {max_pages} 页限制。")
    return page_count


def _extract_pdf_text(path: Path, page_count: int) -> list[str]:
    result = [""] * page_count
    try:
        with pdfplumber.open(str(path)) as document:
            for index, page in enumerate(document.pages[:page_count]):
                result[index] = (page.extract_text() or "").strip()
    except Exception:
        return result
    return result


def _render_pdf(path: Path, work_dir: Path, page_count: int) -> list[Path]:
    output_dir = work_dir / "pages"
    output_dir.mkdir(parents=True, exist_ok=True)
    prefix = output_dir / "page"
    _run(
        [
            "pdftoppm",
            "-png",
            "-r",
            str(PDF_RENDER_DPI),
            "-f",
            "1",
            "-l",
            str(page_count),
            str(path),
            str(prefix),
        ],
        timeout=900,
    )
    pages = sorted(output_dir.glob("page-*.png"))
    if len(pages) != page_count:
        raise TrendDocumentError("PDF 页面渲染不完整。")
    return pages


def _available_tesseract_language() -> str:
    if not shutil.which("tesseract"):
        return ""
    try:
        result = _run(["tesseract", "--list-langs"], timeout=30)
    except TrendDocumentError:
        return ""
    languages = set(result.stdout.split())
    if {"chi_sim", "eng"}.issubset(languages):
        return "chi_sim+eng"
    if "chi_sim" in languages:
        return "chi_sim"
    return "eng" if "eng" in languages else ""


def _ocr_pages(page_paths: list[Path], extracted_text: list[str]) -> tuple[list[str], list[str]]:
    language = _available_tesseract_language()
    if not language:
        return extracted_text, ["当前运行环境没有可用 OCR 语言包，扫描文字主要依赖视觉模型识别。"]
    warnings: list[str] = []
    for index, page_path in enumerate(page_paths):
        if len(extracted_text[index].strip()) >= 80:
            continue
        try:
            result = _run(
                ["tesseract", str(page_path), "stdout", "-l", language, "--psm", "6"],
                timeout=120,
            )
            ocr_text = result.stdout.strip()
            if ocr_text:
                extracted_text[index] = "\n".join(
                    item for item in [extracted_text[index].strip(), ocr_text] if item
                )
        except TrendDocumentError:
            warnings.append(f"第 {index + 1} 页 OCR 失败，仍会使用页面图像分析。")
    return extracted_text, warnings


def prepare_trend_document(
    source: Path,
    work_dir: Path,
    *,
    max_bytes: int = 100 * 1024 * 1024,
    max_pages: int = 80,
) -> PreparedTrendDocument:
    source = source.resolve()
    validate_trend_file(source, max_bytes=max_bytes, max_pages=max_pages)
    work_dir.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower()

    if suffix in IMAGE_EXTENSIONS:
        output_dir = work_dir / "pages"
        output_dir.mkdir(parents=True, exist_ok=True)
        page_path = output_dir / "page-001.png"
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(source) as image:
                    image.seek(0)
                    source_pixels = int(image.width) * int(image.height)
                    if source_pixels > TREND_IMAGE_MAX_DECODE_PIXELS:
                        image.draft("RGB", (TREND_IMAGE_MAX_SIDE, TREND_IMAGE_MAX_SIDE))
                        drafted_pixels = int(image.width) * int(image.height)
                        if drafted_pixels > TREND_IMAGE_MAX_DECODE_PIXELS:
                            raise TrendDocumentError("图片像素过大，无法安全解析。")
                    image.thumbnail((TREND_IMAGE_MAX_SIDE, TREND_IMAGE_MAX_SIDE))
                    image.convert("RGB").save(page_path, format="PNG")
        except TrendDocumentError:
            raise
        except (Image.DecompressionBombError, UnidentifiedImageError, OSError) as exc:
            raise TrendDocumentError("图片已损坏或无法读取。") from exc
        page_paths = [page_path]
        page_texts = [""]
    else:
        pdf_path = source if suffix in PDF_EXTENSIONS else _office_to_pdf(source, work_dir)
        page_count = _pdf_page_count(pdf_path, max_pages)
        page_texts = _extract_pdf_text(pdf_path, page_count)
        page_paths = _render_pdf(pdf_path, work_dir, page_count)

    page_texts, ocr_warnings = _ocr_pages(page_paths, page_texts)
    combined = "\n\n".join(
        f"[第 {index + 1} 页]\n{text}" for index, text in enumerate(page_texts) if text.strip()
    )
    return PreparedTrendDocument(
        page_paths=tuple(page_paths),
        page_texts=tuple(page_texts),
        page_count=len(page_paths),
        combined_text=combined,
        warnings=tuple(ocr_warnings),
    )
