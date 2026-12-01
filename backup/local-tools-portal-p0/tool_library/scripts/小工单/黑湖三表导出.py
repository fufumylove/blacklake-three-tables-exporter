#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""黑湖小工单三表导出。

从一份「产品制造工序工价表」总文件生成三份 xlsx：
工序（8 列）、工艺路线（3 列）、绩效（13 列）。

用法：
    python 黑湖三表导出.py --input "总文件.xlsx"
    python 黑湖三表导出.py --input "总文件.xlsx" --output-dir ./output
    python 黑湖三表导出.py --input test1.xlsx --allow-missing

--allow-missing 用于产品号/产品名称/工价缺失的手写模板：缺失字段留空，
编号不加多余连字符，文件名回退为源文件名。不传该参数时为严格模式，
缺产品信息会直接报错。

说明：输出列规则已确认：工序 8 列 / 工艺路线 3 列 / 绩效 13 列。

依赖由项目 requirements.txt 管理（openpyxl==3.1.5）；脚本运行时不联网安装依赖。
"""

from __future__ import annotations

import argparse
import re
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import BadZipFile

try:
    from openpyxl import Workbook, load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
except ImportError as exc:  # pragma: no cover - 由项目依赖管理保证
    raise SystemExit(
        "缺少 openpyxl，请在项目虚拟环境中执行 pip install -r requirements.txt"
    ) from exc


# ---------------------------------------------------------------------------
# 配置常量
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SectionSpec:
    cn_numeral: str
    key: str
    letter: str
    route_no: int


SECTION_SPECS = (
    SectionSpec("一", "车工", "A", 1),
    SectionSpec("二", "手工", "B", 2),
    SectionSpec("三", "备料", "C", 3),
    SectionSpec("四", "包装", "D", 4),
    SectionSpec("五", "裁剪", "E", 5),
)
SECTION_BY_CN = {spec.cn_numeral: spec for spec in SECTION_SPECS}
SECTION_BY_KEY = {spec.key: spec for spec in SECTION_SPECS}
SECTION_ORDER = tuple(spec.key for spec in SECTION_SPECS)

TABLE_ORDER = ("process", "route", "performance")


SECTION_TITLE_RE = re.compile(r"^[一二三四五]、(.*)工序$")
PRODUCT_NAME_RE = re.compile(r"产品名称[:：]\s*(.+)")
PRODUCT_NO_RE = re.compile(r"产品(?:编号|号)[:：]\s*([0-9]+(?:_[0-9]+)*)")

PROCESS_HEADERS = (
    "工序编号",
    "工序名称",
    "报工权限",
    "报工数配比",
    "不良品项列表",
    "加工类型",
    "默认供应商",
    "任务打卡",
)
ROUTE_HEADERS = ("工艺路线编号", "工艺路线名称", "工序列表")
PERFORMANCE_HEADERS = (
    "产品编号",
    "产品名称",
    "产品规格",
    "工序名称",
    "计价方式",
    "工资单价（元）",
    "标准产出",
    "标准工时（秒）",
    "辅助参数01",
    "辅助参数02",
    "辅助参数03",
    "辅助参数04",
    "辅助参数05",
)

REPORT_PERMISSION = "所有人"
REPORT_RATIO = 1
DEFECT_ITEM = "其他"
PAY_METHOD = "计件"

FILE_TEMPLATES = {
    "process": "1.工序-{product_no}#{product_name}.xlsx",
    "route": "2.工艺路线-{product_no}#{product_name}.xlsx",
    "performance": "3.绩效-{product_no}#{product_name}.xlsx",
}
STEM_FALLBACK_TEMPLATES = {
    "process": "1.工序-{stem}.xlsx",
    "route": "2.工艺路线-{stem}.xlsx",
    "performance": "3.绩效-{stem}.xlsx",
}
ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class Operation:
    section_key: str
    index: int
    name: str
    price: float | None = None
    source_row: int = 0

    @property
    def letter(self) -> str:
        return SECTION_BY_KEY[self.section_key].letter

    def code(self, product_no: str) -> str:
        prefix = f"{product_no}-" if product_no else ""
        return f"{prefix}{self.letter}{self.index:02d}"

    def display_name(self, product_name: str) -> str:
        suffix = f"-{product_name}" if product_name else ""
        return f"{self.name}{suffix}"


@dataclass
class Section:
    key: str
    operations: list[Operation] = field(default_factory=list)

    @property
    def spec(self) -> SectionSpec:
        return SECTION_BY_KEY[self.key]


@dataclass
class ProductInfo:
    product_no: str
    product_name: str
    sections: dict[str, Section] = field(default_factory=dict)
    source_stem: str = ""

    @property
    def operations(self) -> list[Operation]:
        result: list[Operation] = []
        for key in SECTION_ORDER:
            section = self.sections.get(key)
            if section:
                result.extend(section.operations)
        return result


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _safe_text(value: str) -> str:
    """避免用户数据被 Excel 当作公式执行。"""
    return f"'{value}" if value and value[0] in "=+-@" else value


def _split_stem_product_info(stem: str) -> tuple[str, str]:
    """Prefer product number/name embedded in the uploaded filename."""
    if "#" not in stem:
        return "", ""
    product_no, product_name = stem.split("#", 1)
    return product_no.strip(), product_name.strip()


def _find_product_info(
    ws,
    *,
    allow_missing: bool = False,
    filename_product_no: str = "",
    filename_product_name: str = "",
) -> tuple[str, str]:
    product_no = filename_product_no.strip()
    product_name = filename_product_name.strip()
    for row in ws.iter_rows():
        for cell in row:
            value = cell.value
            if not isinstance(value, str):
                continue
            if not product_no:
                match = PRODUCT_NO_RE.search(value)
                if match:
                    product_no = match.group(1)
            if not product_name:
                match = PRODUCT_NAME_RE.search(value)
                if match:
                    product_name = match.group(1).strip()
            if product_no and product_name:
                return product_no, product_name
    if allow_missing:
        return product_no, product_name
    missing = []
    if not product_name:
        missing.append("产品名称")
    if not product_no:
        missing.append("产品号/产品编号")
    raise ValueError(f"总文件缺少{'、'.join(missing)}信息（应位于 A4 / D4 附近）")


def _find_titles(ws) -> dict[str, tuple[int, int, SectionSpec]]:
    titles: dict[str, tuple[int, int, SectionSpec]] = {}
    for col in (1, 4):
        for row in range(1, ws.max_row + 1):
            value = ws.cell(row=row, column=col).value
            if not isinstance(value, str):
                continue
            match = SECTION_TITLE_RE.match(value.strip())
            if not match:
                continue
            cn = value.strip()[0]
            spec = SECTION_BY_CN.get(cn)
            if spec is None or spec.key != match.group(1):
                raise ValueError(f"第 {row} 行章节标题无法识别：{value}")
            if spec.key in titles:
                raise ValueError(f"章节「{spec.key}」出现多次")
            titles[spec.key] = (col, row, spec)
    return titles


def _parse_price(value: object, row: int) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            price = float(value.strip())
        except ValueError:
            warnings.warn(f"第 {row} 行工价「{value}」无法解析，已跳过", stacklevel=2)
            return None
        warnings.warn(f"第 {row} 行工价为文本「{value}」，已转为数值 {price}", stacklevel=2)
        return price
    return None


def parse_sheet(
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
    titles = _find_titles(ws)

    by_column: dict[int, list[tuple[int, str]]] = {}
    for key, (col, row, _) in titles.items():
        by_column.setdefault(col, []).append((row, key))
    for rows in by_column.values():
        rows.sort()

    sections: dict[str, Section] = {}
    for key in SECTION_ORDER:
        if key not in titles:
            continue
        col, title_row, _ = titles[key]
        name_col = col + 1
        price_col = col + 2
        following = [r for r, k in by_column[col] if r > title_row]
        end_row = min(following) if following else ws.max_row + 1

        section = Section(key=key)
        for row in range(title_row + 1, end_row):
            name = _text(ws.cell(row=row, column=name_col).value)
            if not name:
                continue
            seq = _text(ws.cell(row=row, column=col).value)
            price_cell = ws.cell(row=row, column=price_col)
            if section.operations and not seq and not _text(price_cell.value):
                break
            price = _parse_price(price_cell.value, row)
            if price is None and not allow_missing:
                raise ValueError(
                    f"工作表「{ws.title}」第 {row} 行工序「{name}」工价缺失，"
                    "请补齐工价或使用 --allow-missing"
                )
            section.operations.append(
                Operation(
                    section_key=key,
                    index=len(section.operations) + 1,
                    name=name,
                    price=price,
                    source_row=row,
                )
            )
        sections[key] = section

    return ProductInfo(product_no=product_no, product_name=product_name, sections=sections)


def parse_workbook(path: str | Path, *, allow_missing: bool = False) -> ProductInfo:
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"总文件不存在：{source}")
    if source.suffix.lower() != ".xlsx":
        raise ValueError(f"仅支持 .xlsx 文件：{source}")
    filename_product_no, filename_product_name = _split_stem_product_info(source.stem)
    # 非只读加载：兼容部分导出文件缺少 dimension 标签的情况
    wb = load_workbook(source, data_only=True)
    try:
        if "Sheet1" not in wb.sheetnames:
            raise ValueError(f"总文件缺少 Sheet1 工作表：{source}")
        info = parse_sheet(
            wb["Sheet1"],
            allow_missing=allow_missing,
            filename_product_no=filename_product_no,
            filename_product_name=filename_product_name,
        )
        info.source_stem = source.stem
        return info
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------
def _new_sheet(headers: tuple[str, ...]):
    wb = Workbook()
    ws = wb.active
    ws.append(list(headers))
    return wb, ws


def generate_process_workbook(info: ProductInfo):
    wb, ws = _new_sheet(PROCESS_HEADERS)
    for op in info.operations:
        ws.append(
            [
                op.code(info.product_no),
                _safe_text(op.display_name(info.product_name)),
                REPORT_PERMISSION,
                REPORT_RATIO,
                DEFECT_ITEM,
                None,
                None,
                None,
            ]
        )
    return wb


def generate_route_workbook(info: ProductInfo):
    wb, ws = _new_sheet(ROUTE_HEADERS)
    prefix = f"{info.product_no}-" if info.product_no else ""
    suffix = f"-{info.product_name}" if info.product_name else ""
    for key in SECTION_ORDER:
        section = info.sections.get(key)
        if section is None:
            continue
        route_no = section.spec.route_no
        names = [_safe_text(op.display_name(info.product_name)) for op in section.operations]
        ws.append(
            [
                f"{prefix}{route_no:02d}",
                _safe_text(f"{key}{suffix}"),
                "，".join(names),
            ]
        )
    return wb


def generate_performance_workbook(info: ProductInfo):
    wb, ws = _new_sheet(PERFORMANCE_HEADERS)
    for op in info.operations:
        ws.append(
            [
                _safe_text(info.product_no) or None,
                _safe_text(info.product_name) or None,
                None,
                _safe_text(op.display_name(info.product_name)),
                PAY_METHOD,
                op.price,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            ]
        )
    return wb


def output_filename(kind: str, info: ProductInfo) -> str:
    if not info.product_no and not info.product_name:
        return STEM_FALLBACK_TEMPLATES[kind].format(stem=info.source_stem)
    safe_name = ILLEGAL_FILENAME_CHARS.sub("_", info.product_name)
    return FILE_TEMPLATES[kind].format(product_no=info.product_no, product_name=safe_name)


def generate_all(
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


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从工价表总文件生成工序、工艺路线、绩效 xlsx",
        epilog=(
            "示例：python 黑湖三表导出.py --input 总文件.xlsx "
            "[--output-dir 目录] [--allow-missing] [--tables process route]\n"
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


def _validated_tables(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    if not values:
        raise ValueError("--tables 至少选择：process/route/performance")
    invalid = [value for value in values if value not in TABLE_ORDER]
    if invalid:
        raise ValueError(f"无效的 --tables 值：{', '.join(invalid)}")
    return [kind for kind in TABLE_ORDER if kind in values]


def main(argv: list[str] | None = None) -> int:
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


if __name__ == "__main__":
    raise SystemExit(main())
