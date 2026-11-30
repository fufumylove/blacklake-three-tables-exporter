"""Inbox upload helpers for product-library source files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from portal_tools.product_library.view_model import product_library_safe_path_component


PRODUCT_LIBRARY_BLOCKED_INBOX_EXTENSIONS = {
    ".app",
    ".bat",
    ".cmd",
    ".com",
    ".exe",
    ".fish",
    ".jar",
    ".js",
    ".jse",
    ".mjs",
    ".msi",
    ".php",
    ".ps1",
    ".py",
    ".pyc",
    ".pyo",
    ".pyw",
    ".scr",
    ".sh",
    ".vb",
    ".vbs",
    ".wsf",
    ".zsh",
}
PRODUCT_LIBRARY_SKIPPED_INBOX_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}


@dataclass(frozen=True)
class ProductLibraryInboxSaveResult:
    batch_dir: Path
    saved_files: list[str]
    skipped_files: list[str]
    total_bytes: int
    log_text: str
    summary: dict[str, object]


def product_library_safe_inbox_relpath(filename: object) -> Path | None:
    raw = str(filename or "").replace("\\", "/").replace("\x00", "").strip()
    parts: list[str] = []
    for raw_part in raw.split("/"):
        part = raw_part.strip()
        if not part or part in {".", ".."}:
            continue
        parts.append(product_library_safe_path_component(part, fallback="item"))
    if not parts:
        return None
    return Path(*parts)


def product_library_inbox_file_allowed(filename: object) -> tuple[bool, str]:
    raw_name = str(filename or "").replace("\\", "/").strip()
    basename = Path(raw_name).name.strip()
    if not basename:
        return False, "文件名为空"
    lower_name = basename.lower()
    if lower_name in PRODUCT_LIBRARY_SKIPPED_INBOX_NAMES or lower_name.startswith("._"):
        return False, "系统隐藏文件"
    suffix = Path(basename).suffix.lower()
    if suffix in PRODUCT_LIBRARY_BLOCKED_INBOX_EXTENSIONS:
        return False, "脚本或可执行文件暂不接收"
    return True, ""


def _unique_inbox_target_path(base_target_path: Path) -> Path:
    target_path = base_target_path
    duplicate_index = 2
    while target_path.exists():
        target_path = base_target_path.with_name(
            f"{base_target_path.stem}_{duplicate_index}{base_target_path.suffix}"
        )
        duplicate_index += 1
    return target_path


def save_product_library_inbox_files(
    *,
    batch_token: str,
    inbox_dir: Path,
    uploads: Sequence[object],
    submitted_relpaths: Sequence[object],
    log_saved_upload: Callable[..., None],
    format_storage_bytes: Callable[[int], str],
) -> ProductLibraryInboxSaveResult:
    batch_dir = inbox_dir / batch_token
    batch_dir.mkdir(parents=True, exist_ok=True)
    saved_files: list[str] = []
    skipped_files: list[str] = []
    total_bytes = 0

    for index, upload in enumerate(uploads):
        filename = str(getattr(upload, "filename", "") or "").strip()
        if not filename:
            continue
        submitted_relpath = str(submitted_relpaths[index] if index < len(submitted_relpaths) else "").strip()
        source_name = submitted_relpath or filename
        allowed, reason = product_library_inbox_file_allowed(filename)
        relpath = product_library_safe_inbox_relpath(source_name)
        if not allowed or relpath is None:
            skipped_files.append(f"{filename}：{reason or '无法识别文件名'}")
            continue

        base_target_path = batch_dir / relpath
        target_path = _unique_inbox_target_path(base_target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        upload.save(target_path)
        log_saved_upload(target_path, field_name="产品资料库原始资料", original_name=source_name)
        saved_relpath = target_path.relative_to(batch_dir).as_posix()
        saved_files.append(saved_relpath)
        try:
            total_bytes += target_path.stat().st_size
        except OSError:
            pass

    if not saved_files:
        raise ValueError("没有收到可保存的原始资料文件。")

    log_lines = [
        "已保存：",
        *[f"- {name}" for name in saved_files],
    ]
    if skipped_files:
        log_lines.extend(["", "已跳过：", *[f"- {name}" for name in skipped_files]])
    log_text = "\n".join(log_lines)
    (batch_dir / "上传清单.txt").write_text(log_text, encoding="utf-8")
    summary = {
        "files": saved_files[:200],
        "file_count": len(saved_files),
        "skipped_count": len(skipped_files),
        "total_bytes": total_bytes,
        "total_label": format_storage_bytes(total_bytes),
    }
    return ProductLibraryInboxSaveResult(
        batch_dir=batch_dir,
        saved_files=saved_files,
        skipped_files=skipped_files,
        total_bytes=total_bytes,
        log_text=log_text,
        summary=summary,
    )
