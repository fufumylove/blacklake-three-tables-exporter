from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from processors import build_domestic_invoice_workbook_bytes, domestic_output_name


def export_domestic_invoice_summary(pdf_dir: Path, output_path: Path | None = None) -> Path:
    pdf_dir = Path(pdf_dir).expanduser().resolve()
    if not pdf_dir.is_dir():
        raise FileNotFoundError(f"找不到 PDF 文件夹: {pdf_dir}")

    target = Path(output_path).expanduser().resolve() if output_path else pdf_dir / domestic_output_name(pdf_dir.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(build_domestic_invoice_workbook_bytes(pdf_dir))
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="把一批国内发票 PDF 汇总成 Excel。")
    parser.add_argument("pdf_dir", help="国内发票 PDF 文件夹")
    parser.add_argument("-o", "--output", help="输出 Excel 路径", default="")
    args = parser.parse_args()

    output = export_domestic_invoice_summary(Path(args.pdf_dir), Path(args.output) if args.output else None)
    print(f"已生成: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
