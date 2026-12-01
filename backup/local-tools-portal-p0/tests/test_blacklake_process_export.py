# -*- coding: utf-8 -*-
"""黑湖小工单三表导出脚本的 CLI 级测试。

注意：输出列规则已确认：工序 8 列 / 工艺路线 3 列 / 绩效 13 列。
本测试只覆盖命令行脚本，不覆盖网页入口、注册表、runner 隔离与 ZIP 下载。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tool_library" / "scripts" / "小工单" / "黑湖三表导出.py"

SECTIONS = (
    ("A", 5, "一", "车工", 28),
    ("D", 5, "二", "手工", 4),
    ("D", 13, "三", "备料", 5),
    ("D", 19, "四", "包装", 8),
    ("D", 29, "五", "裁剪", 16),
)


def make_source(
    path: Path,
    *,
    product_no: str = "00123",
    product_name: str = "测试包（红色）",
    sections: tuple = SECTIONS,
    product_no_label: str = "产品号",
) -> Path:
    """生成合成总文件；默认五章齐全，可按需指定章节与产品号标签。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "产品制造工序工价表"
    if product_no:
        ws["A4"] = f"产品名称：{product_name}"
    if product_no:
        ws["D4"] = f"{product_no_label}：{product_no}"

    for col, title_row, cn, key, _ in sections:
        ws[f"{col}{title_row}"] = f"{cn}、{key}工序"
        price_col = "C" if col == "A" else "F"
        ws[f"{price_col}{title_row}"] = "工价"
        name_col = "B" if col == "A" else "E"
        seq_col = "A" if col == "A" else "D"
        for index in (1, 2):
            row = title_row + index
            ws[f"{seq_col}{row}"] = index
            ws[f"{name_col}{row}"] = f"{key}{index}"

    wb.save(path)
    return path


def make_priced_source(
    path: Path,
    *,
    product_no: str,
    product_name: str,
    sections: tuple = SECTIONS,
    product_no_label: str = "产品号",
) -> Path:
    make_source(
        path,
        product_no=product_no,
        product_name=product_name,
        sections=sections,
        product_no_label=product_no_label,
    )
    wb = load_workbook(path)
    ws = wb.active
    for col, title_row, _, _, _ in sections:
        price_col = "C" if col == "A" else "F"
        ws[f"{price_col}{title_row + 1}"] = 0.1
        ws[f"{price_col}{title_row + 2}"] = 0.2
    wb.save(path)
    wb.close()
    return path


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def read_sheet(path: Path):
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        return ws.max_row, ws.max_column, [[cell.value for cell in row] for row in ws.iter_rows()]
    finally:
        wb.close()


def read_cell(path: Path, coordinate: str) -> tuple[object, str]:
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        cell = wb.active[coordinate]
        return cell.value, cell.data_type
    finally:
        wb.close()


class BlacklakeProcessExportTest(unittest.TestCase):
    def test_complete_workbook_generates_three_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "00123#测试包（红色）.xlsx",
                product_no="00123",
                product_name="测试包（红色）",
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("已生成", result.stdout)
            names = sorted(p.name for p in out.glob("*.xlsx"))
            self.assertEqual(
                names,
                [
                    "1.工序-00123#测试包（红色）.xlsx",
                    "2.工艺路线-00123#测试包（红色）.xlsx",
                    "3.绩效-00123#测试包（红色）.xlsx",
                ],
            )

            rows_p, cols_p, process = read_sheet(out / names[0])
            self.assertEqual((rows_p, cols_p), (11, 8))
            self.assertEqual(process[0][:5], ["工序编号", "工序名称", "报工权限", "报工数配比", "不良品项列表"])
            self.assertEqual(
                process[1][:5],
                ["00123-A01", "车工1-测试包（红色）", "所有人", 1, "其他"],
            )
            self.assertEqual(process[1][5:8], [None, None, None])

            rows_r, cols_r, route = read_sheet(out / names[1])
            self.assertEqual((rows_r, cols_r), (6, 3))
            self.assertEqual([row[0] for row in route[1:]], ["00123-01", "00123-02", "00123-03", "00123-04", "00123-05"])
            self.assertEqual(route[1][2], "车工1-测试包（红色），车工2-测试包（红色）")

            rows_f, cols_f, performance = read_sheet(out / names[2])
            self.assertEqual((rows_f, cols_f), (11, 13))
            self.assertEqual(performance[1][0], "00123")
            self.assertEqual(performance[1][1], "测试包（红色）")
            self.assertEqual(performance[1][4], "计件")
            self.assertEqual(performance[1][5], 0.1)

    def test_lenient_blank_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root / "空白模板.xlsx", product_no="", product_name="")
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out), "--allow-missing")

            self.assertEqual(result.returncode, 0, result.stderr)
            names = sorted(p.name for p in out.glob("*.xlsx"))
            self.assertEqual(
                names,
                ["1.工序-空白模板.xlsx", "2.工艺路线-空白模板.xlsx", "3.绩效-空白模板.xlsx"],
            )
            rows_p, cols_p, process = read_sheet(out / names[0])
            self.assertEqual((rows_p, cols_p), (11, 8))
            self.assertEqual(process[1][0], "A01")
            self.assertEqual(process[1][1], "车工1")
            rows_r, cols_r, route = read_sheet(out / names[1])
            self.assertEqual((rows_r, cols_r), (6, 3))
            self.assertEqual([row[0] for row in route[1:]], ["01", "02", "03", "04", "05"])
            rows_f, cols_f, performance = read_sheet(out / names[2])
            self.assertEqual((rows_f, cols_f), (11, 13))
            self.assertEqual(performance[1][0], None)
            self.assertEqual(performance[1][1], None)
            self.assertEqual(performance[1][4], "计件")
            self.assertEqual(performance[1][5], None)

    def test_strict_mode_requires_product_info(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root / "无产品信息.xlsx", product_no="", product_name="")
            result = run_script("--input", str(source), "--output-dir", str(root / "out"))

            self.assertEqual(result.returncode, 1)
            self.assertIn("缺少产品名称", result.stderr)
            self.assertIn("产品号", result.stderr)

    def test_illegal_filename_chars_are_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "非法字符单元格.xlsx",
                product_no="00123",
                product_name="测试:包/红色",
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))

            self.assertEqual(result.returncode, 0, result.stderr)
            names = sorted(p.name for p in out.glob("*.xlsx"))
            self.assertEqual(
                names,
                [
                    "1.工序-00123#测试_包_红色.xlsx",
                    "2.工艺路线-00123#测试_包_红色.xlsx",
                    "3.绩效-00123#测试_包_红色.xlsx",
                ],
            )
            _, _, process = read_sheet(out / names[0])
            self.assertEqual(process[1][1], "车工1-测试:包/红色")

    def test_missing_input_file_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "不存在.xlsx"
            result = run_script("--input", str(missing), "--output-dir", str(Path(tmp) / "out"))

            self.assertEqual(result.returncode, 1)
            self.assertIn("不存在", result.stderr)

    def test_strict_mode_reports_missing_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root / "缺价.xlsx")
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))

            self.assertEqual(result.returncode, 1)
            self.assertIn("工价缺失", result.stderr)
            self.assertIn("第 6 行", result.stderr)
            self.assertIn("车工1", result.stderr)
            self.assertFalse(out.exists())

    def test_corrupt_xlsx_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "损坏.xlsx"
            source.write_text("not an xlsx", encoding="utf-8")
            result = run_script("--input", str(source), "--output-dir", str(root / "out"))

            self.assertEqual(result.returncode, 1)
            self.assertTrue("损坏" in result.stderr or "无效" in result.stderr)

    def test_footer_row_after_last_section_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "页脚.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            wb = load_workbook(source)
            wb.active["E33"] = "页脚说明"
            wb.save(source)
            wb.close()

            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)

            rows, cols, process = read_sheet(out / "1.工序-00123#测试包（红色）.xlsx")
            self.assertEqual((rows, cols), (11, 8))
            self.assertFalse(any("页脚说明" in (row[1] or "") for row in process))

    def test_blank_row_between_operations_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "空行用例.xlsx",
                product_no="00123",
                product_name="测试包（红色）",
                sections=(("A", 5, "一", "车工", 28),),
            )
            wb = load_workbook(source)
            ws = wb.active
            ws["A6"], ws["B6"], ws["C6"] = 1, "测试1", 0
            for coord in ("A7", "B7", "C7"):
                ws[coord] = None
            ws["A8"], ws["B8"], ws["C8"] = 2, "测试2", 0
            ws["A9"], ws["B9"], ws["C9"] = 3, "测试3", 0
            for row in range(10, 14):
                ws.cell(row=row, column=1).value = row - 4
                ws.cell(row=row, column=2).value = None
                ws.cell(row=row, column=3).value = None
            wb.save(source)
            wb.close()

            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)
            rows, cols, process = read_sheet(out / "1.工序-00123#测试包（红色）.xlsx")
            self.assertEqual((rows, cols), (4, 8))
            names = [row[1] for row in process[1:]]
            self.assertEqual(
                names,
                [
                    "测试1-测试包（红色）",
                    "测试2-测试包（红色）",
                    "测试3-测试包（红色）",
                ],
            )

    def test_formula_injection_is_neutralized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priced = make_priced_source(
                root / "公式.xlsx", product_no="00123", product_name="=1+1"
            )
            out = root / "out"
            result = run_script("--input", str(priced), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)

            performance = out / "3.绩效-00123#=1+1.xlsx"
            value, data_type = read_cell(performance, "B2")
            self.assertNotEqual(data_type, "f")
            self.assertEqual(value, "'=1+1")

            blank = make_source(root / "公式模板.xlsx", product_no="", product_name="")
            wb = load_workbook(blank)
            cell = wb.active["B6"]
            cell.value = "=1+1"
            cell.data_type = "s"  # 源表按文本存储，避免 openpyxl 当成公式
            wb.save(blank)
            wb.close()
            lenient_out = root / "lenient_out"
            result = run_script(
                "--input", str(blank), "--output-dir", str(lenient_out), "--allow-missing"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            value, data_type = read_cell(lenient_out / "1.工序-公式模板.xlsx", "B2")
            self.assertNotEqual(data_type, "f")
            self.assertEqual(value, "'=1+1")

    def test_zero_price_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "零价.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            wb = load_workbook(source)
            wb.active["C6"] = 0
            wb.save(source)
            wb.close()

            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)
            _, _, performance = read_sheet(out / "3.绩效-00123#测试包（红色）.xlsx")
            self.assertEqual(performance[1][5], 0)

    def test_lenient_mode_keeps_missing_price_as_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "部分缺价.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            wb = load_workbook(source)
            wb.active["C7"] = None
            wb.save(source)
            wb.close()

            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out), "--allow-missing"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            _, _, performance = read_sheet(out / "3.绩效-00123#测试包（红色）.xlsx")
            self.assertEqual(performance[1][5], 0.1)
            self.assertIsNone(performance[2][5])

    def test_missing_last_section_keeps_route_numbers_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "四章.xlsx",
                product_no="00123",
                product_name="测试包（红色）",
                sections=SECTIONS[:4],
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)

            rows, cols, route = read_sheet(out / "2.工艺路线-00123#测试包（红色）.xlsx")
            self.assertEqual((rows, cols), (5, 3))
            self.assertEqual(
                [row[0] for row in route[1:]],
                ["00123-01", "00123-02", "00123-03", "00123-04"],
            )
            self.assertFalse(any("裁剪" in (row[1] or "") for row in route))

    def test_only_two_sections_keep_original_route_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "两章.xlsx",
                product_no="00123",
                product_name="测试包（红色）",
                sections=(SECTIONS[0], SECTIONS[4]),
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)

            _, _, route = read_sheet(out / "2.工艺路线-00123#测试包（红色）.xlsx")
            self.assertEqual([row[0] for row in route[1:]], ["00123-01", "00123-05"])
            self.assertEqual([row[1] for row in route[1:]], ["车工-测试包（红色）", "裁剪-测试包（红色）"])

    def test_product_no_label_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "产品编号.xlsx",
                product_no="00123",
                product_name="测试包（红色）",
                product_no_label="产品编号",
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)

            names = sorted(p.name for p in out.glob("*.xlsx"))
            self.assertTrue(all("00123" in name for name in names))
            _, _, performance = read_sheet(out / "3.绩效-00123#测试包（红色）.xlsx")
            self.assertEqual(performance[1][0], "00123")

    def test_no_sections_yields_header_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "零章节.xlsx",
                product_no="00123",
                product_name="测试包（红色）",
                sections=(),
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)

            for name in (
                "1.工序-00123#测试包（红色）.xlsx",
                "2.工艺路线-00123#测试包（红色）.xlsx",
                "3.绩效-00123#测试包（红色）.xlsx",
            ):
                rows, _, _ = read_sheet(out / name)
                self.assertEqual(rows, 1)

    def test_explicit_all_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "全选.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out),
                "--tables", "process", "route", "performance",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(list(out.glob("*.xlsx"))), 3)

    def test_tables_single_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "仅工序.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out), "--tables", "process"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [p.name for p in out.glob("*.xlsx")],
                ["1.工序-00123#测试包（红色）.xlsx"],
            )

    def test_tables_single_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "仅路线.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out), "--tables", "route"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [p.name for p in out.glob("*.xlsx")],
                ["2.工艺路线-00123#测试包（红色）.xlsx"],
            )

    def test_tables_single_performance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "仅绩效.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out), "--tables", "performance"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [p.name for p in out.glob("*.xlsx")],
                ["3.绩效-00123#测试包（红色）.xlsx"],
            )

    def test_tables_subset_keeps_canonical_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "子集.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out),
                "--tables", "performance", "process", "performance",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(p.name for p in out.glob("*.xlsx")),
                [
                    "1.工序-00123#测试包（红色）.xlsx",
                    "3.绩效-00123#测试包（红色）.xlsx",
                ],
            )

    def test_tables_invalid_and_empty_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "参数校验.xlsx", product_no="00123", product_name="测试包（红色）"
            )
            invalid = run_script(
                "--input", str(source), "--output-dir", str(root / "out1"),
                "--tables", "bogus",
            )
            self.assertEqual(invalid.returncode, 2)
            self.assertIn("无效的 --tables 值", invalid.stderr)

            empty = run_script(
                "--input", str(source), "--output-dir", str(root / "out2"), "--tables"
            )
            self.assertEqual(empty.returncode, 2)
            self.assertIn("至少选择", empty.stderr)

    def test_allow_missing_with_tables_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_source(root / "宽松工序.xlsx", product_no="", product_name="")
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out),
                "--allow-missing", "--tables", "process",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [p.name for p in out.glob("*.xlsx")],
                ["1.工序-宽松工序.xlsx"],
            )


    def test_filename_product_info_priority_keeps_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "00123_1#测试包（红色）.xlsx",
                product_no="00999",
                product_name="单元格冲突名称",
            )
            out = root / "out"
            result = run_script("--input", str(source), "--output-dir", str(out))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(p.name for p in out.glob("*.xlsx")),
                [
                    "1.工序-00123_1#测试包（红色）.xlsx",
                    "2.工艺路线-00123_1#测试包（红色）.xlsx",
                    "3.绩效-00123_1#测试包（红色）.xlsx",
                ],
            )

    def test_filename_product_info_distinguishes_suffixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for suffix, color in (("1", "绿"), ("2", "棕")):
                source = make_priced_source(
                    root / f"00123_{suffix}#测试包（{color}）.xlsx",
                    product_no="00000",
                    product_name="同一单元格名称",
                )
                out = root / f"out_{suffix}"
                result = run_script(
                    "--input", str(source), "--output-dir", str(out), "--tables", "process"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    [p.name for p in out.glob("*.xlsx")],
                    [f"1.工序-00123_{suffix}#测试包（{color}）.xlsx"],
                )

    def test_filename_without_separator_falls_back_to_cells(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "回退用例.xlsx",
                product_no="00123_1",
                product_name="测试包（回退）",
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out), "--tables", "process"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [p.name for p in out.glob("*.xlsx")],
                ["1.工序-00123_1#测试包（回退）.xlsx"],
            )

    def test_partial_filename_info_falls_back_per_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name_only = make_priced_source(
                root / "#仅名称.xlsx",
                product_no="00123_2",
                product_name="不使用的单元格名称",
            )
            out1 = root / "out1"
            result1 = run_script(
                "--input", str(name_only), "--output-dir", str(out1), "--tables", "process"
            )
            self.assertEqual(result1.returncode, 0, result1.stderr)
            self.assertEqual(
                [p.name for p in out1.glob("*.xlsx")],
                ["1.工序-00123_2#仅名称.xlsx"],
            )

            no_only = make_priced_source(
                root / "00123_2#.xlsx",
                product_no="00000",
                product_name="单元格产品名称",
            )
            wb = load_workbook(no_only)
            wb.active["D4"] = ""
            wb.save(no_only)
            wb.close()
            out2 = root / "out2"
            result2 = run_script(
                "--input", str(no_only), "--output-dir", str(out2), "--tables", "process"
            )
            self.assertEqual(result2.returncode, 0, result2.stderr)
            self.assertEqual(
                [p.name for p in out2.glob("*.xlsx")],
                ["1.工序-00123_2#单元格产品名称.xlsx"],
            )

    def test_filename_multiple_hash_and_surrounding_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = make_priced_source(
                root / "00123_1 # 测试包（细节）#备注.xlsx",
                product_no="00000",
                product_name="不使用的单元格名称",
            )
            out = root / "out"
            result = run_script(
                "--input", str(source), "--output-dir", str(out), "--tables", "process"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [p.name for p in out.glob("*.xlsx")],
                ["1.工序-00123_1#测试包（细节）#备注.xlsx"],
            )


if __name__ == "__main__":
    unittest.main()
