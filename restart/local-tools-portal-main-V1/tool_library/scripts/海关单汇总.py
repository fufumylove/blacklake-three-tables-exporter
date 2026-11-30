from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from processors import build_customs_workbook_bytes, customs_output_name


def _export_from_directory(pdf_dir: Path, output_path: Path | None = None) -> Path:
    target = Path(output_path).expanduser().resolve() if output_path else pdf_dir / customs_output_name(pdf_dir.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(build_customs_workbook_bytes(pdf_dir))
    return target


def export_customs_summary(source_path: Path, output_path: Path | None = None) -> Path:
    source_path = Path(source_path).expanduser().resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"找不到 PDF 来源: {source_path}")

    if source_path.is_dir():
        return _export_from_directory(source_path, output_path=output_path)

    if source_path.is_file() and source_path.suffix.lower() == ".pdf":
        with tempfile.TemporaryDirectory(prefix="portal_customs_single_") as tmpdir:
            temp_dir = Path(tmpdir)
            staged_pdf = temp_dir / source_path.name
            staged_pdf.write_bytes(source_path.read_bytes())
            target = (
                Path(output_path).expanduser().resolve()
                if output_path
                else source_path.parent / f"{source_path.stem}_海关单导出_汇总.xlsx"
            )
            return _export_from_directory(temp_dir, output_path=target)

    raise FileNotFoundError(f"不支持的 PDF 来源: {source_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="把海关单 PDF 汇总成 Excel。")
    parser.add_argument("source_path", help="海关单 PDF 文件夹，或单个 PDF 文件")
    parser.add_argument("-o", "--output", help="输出 Excel 路径", default="")
    args = parser.parse_args()

    output = export_customs_summary(Path(args.source_path), Path(args.output) if args.output else None)
    print(f"已生成: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
