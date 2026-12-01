#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Patch all Blacklake script copies to prefer product info from the file stem."""

from __future__ import annotations

from pathlib import Path

FILES = [
    Path("//wsl.localhost/Ubuntu/home/violet/work/local-tools-portal/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("E:/workbuddy/spaces/2026_11_25_16-46-41/restart/local-tools-portal-main-V1/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("E:/workbuddy/spaces/2026_11_25_16-46-41/backup/local-tools-portal-p0/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("C:/Users/QCAdmin/Desktop/润植东来/小工单/11.27-脚本/黑湖三表导出.py"),
    Path("C:/Users/QCAdmin/Desktop/润植东来/local-tools-portal-main/tool_library/scripts/小工单/黑湖三表导出.py"),
]

HELPER = '''def _split_stem_product_info(stem: str) -> tuple[str, str]:
    """Prefer product number/name embedded in the uploaded filename."""
    if "#" not in stem:
        return "", ""
    product_no, product_name = stem.split("#", 1)
    return product_no.strip(), product_name.strip()


'''

FIND_OLD = '''def _find_product_info(ws, *, allow_missing: bool = False) -> tuple[str, str]:
    product_no = ""
    product_name = ""
'''
FIND_NEW = '''def _find_product_info(
    ws,
    *,
    allow_missing: bool = False,
    filename_product_no: str = "",
    filename_product_name: str = "",
) -> tuple[str, str]:
    product_no = filename_product_no.strip()
    product_name = filename_product_name.strip()
'''

PARSE_SHEET_OLD = '''def parse_sheet(ws, *, allow_missing: bool = False) -> ProductInfo:
    product_no, product_name = _find_product_info(ws, allow_missing=allow_missing)
'''
PARSE_SHEET_NEW = '''def parse_sheet(
    ws,
    *,
    allow_missing: bool = False,
    filename_product_no: str = "",
    filename_product_name: str = "",
) -> ProductInfo:
    product_no, product_name = _find_product_info(
        ws,
        allow_missing=allow_missing,
        filename_product_no=filename_product_no,
        filename_product_name=filename_product_name,
    )
'''

WORKBOOK_CALL_OLD = '        info = parse_sheet(wb["Sheet1"], allow_missing=allow_missing)\n'
WORKBOOK_CALL_NEW = '''        info = parse_sheet(
            wb["Sheet1"],
            allow_missing=allow_missing,
            filename_product_no=filename_product_no,
            filename_product_name=filename_product_name,
        )
'''

WORKBOOK_ANCHOR = '''    if source.suffix.lower() != ".xlsx":
        raise ValueError(f"仅支持 .xlsx 文件：{source}")
'''
WORKBOOK_INSERT = '''    filename_product_no, filename_product_name = _split_stem_product_info(source.stem)
'''

NO_RE_VARIANTS = [
    'PRODUCT_NO_RE = re.compile(r"产品(?:编号|号)[:：]\\s*(\\d+)")',
    'PRODUCT_NO_RE = re.compile(r"产品号[:：]\\s*(\\d+)")',
]
NO_RE_NEW = 'PRODUCT_NO_RE = re.compile(r"产品(?:编号|号)[:：]\\s*([0-9]+(?:_[0-9]+)*)")'


def patch(path: Path) -> None:
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    if "_split_stem_product_info" in text and "filename_product_no" in text:
        print("already patched", path)
        return

    changed = False
    for old in NO_RE_VARIANTS:
        if old in text:
            text = text.replace(old, NO_RE_NEW, 1)
            changed = True
            break
    if not changed:
        raise SystemExit(f"ERROR: PRODUCT_NO_RE pattern not found in {path}")

    anchor = "def _find_product_info(ws, *, allow_missing: bool = False) -> tuple[str, str]:\n"
    if anchor not in text:
        raise SystemExit(f"ERROR: _find_product_info anchor not found in {path}")
    text = text.replace(anchor, HELPER + FIND_OLD, 1)
    if FIND_OLD not in text:
        raise SystemExit(f"ERROR: FIND_OLD not found in {path}")
    text = text.replace(FIND_OLD, FIND_NEW, 1)

    if PARSE_SHEET_OLD not in text:
        raise SystemExit(f"ERROR: parse_sheet block not found in {path}")
    text = text.replace(PARSE_SHEET_OLD, PARSE_SHEET_NEW, 1)

    if WORKBOOK_ANCHOR not in text:
        raise SystemExit(f"ERROR: parse_workbook anchor not found in {path}")
    text = text.replace(WORKBOOK_ANCHOR, WORKBOOK_ANCHOR + WORKBOOK_INSERT, 1)
    if WORKBOOK_CALL_OLD not in text:
        raise SystemExit(f"ERROR: parse_workbook call not found in {path}")
    text = text.replace(WORKBOOK_CALL_OLD, WORKBOOK_CALL_NEW, 1)

    path.write_bytes(text.encode("utf-8"))
    print("patched", path)


for item in FILES:
    patch(item)
