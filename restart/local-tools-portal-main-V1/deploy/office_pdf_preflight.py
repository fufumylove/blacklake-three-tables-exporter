#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from processors.purchase_dispatch import (
    _is_valid_pdf,
    convert_office_file_to_pdf,
    office_converter_candidates,
)


OFFICE_TEMPLATE_ROOT = PROJECT_ROOT / "tool_library" / "data" / "purchase_inbound"
OFFICE_SMOKE_SOURCES = (
    OFFICE_TEMPLATE_ROOT / "进仓单模板.docx",
    OFFICE_TEMPLATE_ROOT / "装车明细模板.xlsx",
)


def run_preflight(*, probe_only: bool = False) -> None:
    converters = office_converter_candidates()
    if not converters:
        raise RuntimeError(
            "未找到可启动的 LibreOffice/soffice；请安装 LibreOffice，"
            "或设置 PORTAL_OFFICE_CONVERTER。"
        )
    if probe_only:
        return

    missing_sources = [source.name for source in OFFICE_SMOKE_SOURCES if not source.is_file()]
    if missing_sources:
        raise RuntimeError(f"Office 预检模板缺失：{', '.join(missing_sources)}")

    with tempfile.TemporaryDirectory(prefix="portal-office-preflight-") as tmpdir:
        output_dir = Path(tmpdir)
        for source in OFFICE_SMOKE_SOURCES:
            result = convert_office_file_to_pdf(
                source,
                output_dir,
                converters=converters,
            )
            if not result.is_file():
                raise RuntimeError(f"Office 预检没有生成 PDF：{source.name}")
            if not _is_valid_pdf(result):
                raise RuntimeError(f"Office 预检没有生成有效 PDF：{source.name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验证 LibreOffice 及 Office 转 PDF 能力。")
    parser.add_argument("--probe-only", action="store_true", help="只检查 LibreOffice 是否可以启动。")
    args = parser.parse_args(argv)
    try:
        run_preflight(probe_only=args.probe_only)
    except Exception as exc:
        print(f"office_pdf_preflight=FAILED {exc}", file=sys.stderr)
        return 1
    print(f"office_pdf_preflight=OK mode={'probe' if args.probe_only else 'convert'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
