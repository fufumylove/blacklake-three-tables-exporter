#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Apply --tables support to the three Blacklake script copies (idempotent)."""

from __future__ import annotations

import re
from pathlib import Path

FILES = [
    Path("C:/Users/QCAdmin/Desktop/润植东来/小工单/11.27-脚本/黑湖三表导出.py"),
    Path("E:/workbuddy/spaces/2026_11_25_16-46-41/restart/local-tools-portal-main-V1/tool_library/scripts/小工单/黑湖三表导出.py"),
    Path("E:/workbuddy/spaces/2026_11_25_16-46-41/backup/local-tools-portal-p0/tool_library/scripts/小工单/黑湖三表导出.py"),
]

TABLE_ORDER_BLOCK = '''TABLE_ORDER = ("process", "route", "performance")

'''

GENERATE_ALL = '''def generate_all(
    info: ProductInfo, output_dir: str | Path, tables: list[str] | None = None
) -> list[Path]:
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    builders = {
        "process": generate_process_workbook,
        "route": generate_route_workbook,
        "performance": generate_performance_workbook,
    }
    selected = TABLE_ORDER if tables is None else [kind for kind in TABLE_ORDER if kind in tables]
    written = []
    for kind in selected:
        path = target / output_filename(kind, info)
        builders[kind](info).save(path)
        written.append(path)
    return written
'''

PARSER = '''def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从工价表总文件生成工序、工艺路线、绩效 xlsx",
        epilog=(
            "示例：python 黑湖三表导出.py --input 总文件.xlsx "
            "[--output-dir 目录] [--allow-missing] [--tables process route]\\n"
            "--tables 可选值：process（工序表）、route（工艺路线表）、performance（绩效表）；"
            "不传时默认生成三份"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input", required=True, help="总文件 xlsx 路径")
    parser.add_argument("--output-dir", default=None, help="输出目录，默认与输入文件同目录")
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="允许产品信息或工价缺失（字段留空），用于手写空白模板",
    )
    parser.add_argument(
        "--tables",
        nargs="*",
        default=None,
        metavar="TABLE",
        help="只生成指定的表：process / route / performance；默认生成三份",
    )
    return parser
'''

VALIDATE = '''def _validated_tables(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    if not values:
        raise ValueError("--tables 至少选择：process/route/performance")
    invalid = [value for value in values if value not in TABLE_ORDER]
    if invalid:
        raise ValueError(f"无效的 --tables 值：{', '.join(invalid)}")
    return [kind for kind in TABLE_ORDER if kind in values]


'''


def patch(path: Path) -> None:
    text = path.read_text(encoding="utf-8")

    if "TABLE_ORDER = (\"process\", \"route\", \"performance\")" not in text:
        anchor = "SECTION_ORDER = tuple(spec.key for spec in SECTION_SPECS)\n"
        if anchor not in text:
            raise SystemExit(f"ERROR: SECTION_ORDER anchor not found in {path}")
        text = text.replace(anchor, anchor + "\n" + TABLE_ORDER_BLOCK, 1)

    text, n = re.subn(
        r"def generate_all\(info: ProductInfo, output_dir: str \| Path\) -> list\[Path\]:\n.*?\n    return written\n",
        GENERATE_ALL,
        text,
        count=1,
        flags=re.S,
    )
    if n == 0 and "def generate_all(\n    info: ProductInfo, output_dir: str | Path, tables:" not in text:
        raise SystemExit(f"ERROR: generate_all block not found in {path}")

    text, n = re.subn(
        r"def build_parser\(\) -> argparse\.ArgumentParser:\n.*?\n    return parser\n",
        PARSER,
        text,
        count=1,
        flags=re.S,
    )
    if n == 0 and 'parser.add_argument(\n        "--tables",' not in text:
        raise SystemExit(f"ERROR: build_parser block not found in {path}")

    if "def _validated_tables" not in text:
        marker = "def main(argv: list[str] | None = None) -> int:\n"
        if marker not in text:
            raise SystemExit(f"ERROR: main marker not found in {path}")
        text = text.replace(marker, VALIDATE + marker, 1)

    if "tables = _validated_tables(args.tables)" not in text:
        if "_ensure_openpyxl()" in text:
            new_main = '''def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        tables = _validated_tables(args.tables)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if not _ensure_openpyxl():
        return 1
    try:
        info = parse_workbook(args.input, allow_missing=args.allow_missing)
        output_dir = args.output_dir or str(Path(args.input).resolve().parent)
        written = generate_all(info, output_dir, tables=tables)
    except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    for path in written:
        print(f"已生成：{path}")
    return 0
'''
        else:
            new_main = '''def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        tables = _validated_tables(args.tables)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    try:
        info = parse_workbook(args.input, allow_missing=args.allow_missing)
        output_dir = args.output_dir or str(Path(args.input).resolve().parent)
        written = generate_all(info, output_dir, tables=tables)
    except (BadZipFile, InvalidFileException) as exc:
        print(f"错误：总文件损坏或不是有效 xlsx：{exc}", file=sys.stderr)
        return 1
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    for path in written:
        print(f"已生成：{path}")
    return 0
'''
        text, n = re.subn(
            r"def main\(argv: list\[str\] \| None = None\) -> int:\n.*?\n\nif __name__",
            new_main + "\n\nif __name__",
            text,
            count=1,
            flags=re.S,
        )
        if n == 0:
            raise SystemExit(f"ERROR: main block not found in {path}")

    path.write_text(text, encoding="utf-8")
    print("patched", path)


for item in FILES:
    patch(item)
