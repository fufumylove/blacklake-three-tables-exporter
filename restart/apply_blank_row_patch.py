#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Patch Blacklake scripts so blank rows between operations are skipped."""

from __future__ import annotations

from pathlib import Path

FILES = [
    Path("//wsl.localhost/Ubuntu/home/violet/work/local-tools-portal/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("E:/workbuddy/spaces/2026_11_25_16-46-41/restart/local-tools-portal-main-V1/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("E:/workbuddy/spaces/2026_11_25_16-46-41/backup/local-tools-portal-p0/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("C:/Users/QCAdmin/Desktop/润植东来/local-tools-portal-main/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("C:/Users/QCAdmin/Desktop/润植东来/小工单/11.27-脚本/黑湖三表导出.py"),
]

OLD_WITH_BREAK = '''        section = Section(key=key)
        for row in range(title_row + 1, end_row):
            if section.operations and not _text(ws.cell(row=row, column=col).value):
                break
            name = _text(ws.cell(row=row, column=name_col).value)
            if not name:
                continue
            price = _parse_price(ws.cell(row=row, column=price_col).value, row)
'''

OLD_WITHOUT_BREAK = '''        section = Section(key=key)
        for row in range(title_row + 1, end_row):
            name = _text(ws.cell(row=row, column=name_col).value)
            if not name:
                continue
            price = _parse_price(ws.cell(row=row, column=price_col).value, row)
'''

NEW = '''        section = Section(key=key)
        for row in range(title_row + 1, end_row):
            name = _text(ws.cell(row=row, column=name_col).value)
            if not name:
                continue
            seq = _text(ws.cell(row=row, column=col).value)
            price_cell = ws.cell(row=row, column=price_col)
            if section.operations and not seq and not _text(price_cell.value):
                break
            price = _parse_price(price_cell.value, row)
'''

MARKER = "if section.operations and not seq and not _text(price_cell.value):"


def patch(path: Path) -> None:
    raw = path.read_bytes()
    crlf = raw.count(b"\r\n")
    text = raw.decode("utf-8").replace("\r\n", "\n")
    if MARKER in text:
        print("already patched", path)
        return
    if OLD_WITH_BREAK in text:
        text = text.replace(OLD_WITH_BREAK, NEW, 1)
    elif OLD_WITHOUT_BREAK in text:
        text = text.replace(OLD_WITHOUT_BREAK, NEW, 1)
    else:
        raise SystemExit(f"ERROR: parse_sheet loop not found in {path}")
    out = text.replace("\n", "\r\n").encode("utf-8") if crlf else text.encode("utf-8")
    path.write_bytes(out)
    print("patched", path, "crlf", crlf)


for item in FILES:
    patch(item)
