from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side


# ========= 样式参数 =========
FONT_NAME = "Microsoft YaHei"   # 微软雅黑
FONT_SIZE = 9
HEADER_WORDS = {"产品", "工序", "良品数", "单价", "工资"}
GREY = "D9D9D9"
THIN = Side(style="thin", color="000000")
CENTER = Alignment(horizontal="center", vertical="center")


# ========= 1) 分组（尽量均衡行数） =========
def split_by_rowcount_balance_ordered(sheets):
    best_diff = {'value': float('inf')}
    best_split = {'groups': ([], [])}
    _backtrack_split(sheets, 0, [], [], 0, 0, best_diff, best_split)
    return best_split['groups']


def _backtrack_split(sheets, index, g1, g2, s1, s2, best_diff, best_split):
    if index == len(sheets):
        diff = abs(s1 - s2)
        if diff < best_diff['value']:
            best_diff['value'] = diff
            best_split['groups'] = (g1[:], g2[:])
        return

    name, df = sheets[index]
    rows = len(df)

    g1.append((name, df))
    _backtrack_split(sheets, index + 1, g1, g2, s1 + rows, s2, best_diff, best_split)
    g1.pop()

    g2.append((name, df))
    _backtrack_split(sheets, index + 1, g1, g2, s1, s2 + rows, best_diff, best_split)
    g2.pop()


# ========= 2) 组内纵向合并：列名作为第一行，sheet 间插空行 =========
def build_merged_block_with_segments(group):
    """
    返回：
    - merged_df: 纵向拼接后的 DataFrame
    - segments: 每个原 sheet 在 merged_df 中对应的真实行范围（1-based, Excel 行号风格）
      例如：[(1, 21), (23, 49)]
    """
    parts = []
    segments = []
    current_row = 1  # 这里按 Excel 行号来记录，更直观

    for j, (sheet_name, df) in enumerate(group):
        if df is None or df.shape[1] == 0:
            df = pd.DataFrame([[]])

        # 表头行（列名）
        header_row = pd.DataFrame([df.columns.tolist()], columns=df.columns)
        parts.append(header_row)

        # 数据行
        parts.append(df)

        # 记录这个 sheet 的真实范围：表头 + 数据
        start_row = current_row
        end_row = current_row + len(df)  # header 1 行 + df 的 len(df) 行 - 1
        segments.append((start_row, end_row))

        current_row = end_row + 1

        # sheet 之间插入 1 空行
        if j < len(group) - 1:
            parts.append(pd.DataFrame([[""] * df.shape[1]], columns=df.columns))
            current_row += 1

    merged_df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame([[""]])
    return merged_df, segments


# ========= 3) 工具：补行、删 C 列 =========
def pad_rows(df, target_len):
    if len(df) < target_len:
        pad = pd.DataFrame([[""] * df.shape[1]] * (target_len - len(df)), columns=df.columns)
        df = pd.concat([df, pad], ignore_index=True)
    return df


def drop_c_column(df):
    return df.drop(columns=[df.columns[2]]) if df.shape[1] >= 3 else df


# ========= 4) 合并生成 output.xlsx（不额外脚本，内存完成） =========
def build_final_output_df(group_left, group_right):
    # 组内合并，同时拿到每个员工表的真实范围
    left_block, left_segments = build_merged_block_with_segments(group_left)
    right_block, right_segments = build_merged_block_with_segments(group_right)

    # 各自删 C 列
    left_block = drop_c_column(left_block)
    right_block = drop_c_column(right_block)

    # 行数补齐 + 中间空一列
    n = max(len(left_block), len(right_block))
    left_block = pad_rows(left_block, n)
    right_block = pad_rows(right_block, n)

    blank = pd.DataFrame({0: [""] * n})  # 中间空列
    final = pd.concat(
        [left_block.reset_index(drop=True), blank.reset_index(drop=True), right_block.reset_index(drop=True)],
        axis=1
    )

    return final, left_block.shape[1], right_block.shape[1], left_segments, right_segments


# ========= 5) 写出并应用样式 =========
def style_output_excel(xlsx_path, left_width, right_width, left_segments, right_segments):
    wb = load_workbook(xlsx_path)
    ws = wb.active
    max_r, max_c = ws.max_row, ws.max_column

    default_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=False)
    bold_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=True)
    grey_fill = PatternFill("solid", fgColor=GREY)

    # 1) 全表：字体 + 居中；关键词加粗灰底
    for row in ws.iter_rows(min_row=1, max_row=max_r, min_col=1, max_col=max_c):
        for cell in row:
            cell.font = default_font
            cell.alignment = CENTER

            v = str(cell.value).strip() if cell.value is not None else ""
            if v in HEADER_WORDS:
                cell.font = bold_font
                cell.fill = grey_fill

    # 2) 按“每个原始 sheet 的真实范围”加边框 + 最后一行加粗
    sep_col = left_width + 1  # 中间空列

    if left_width >= 1:
        _apply_segments_borders_and_bold_last_row(
            ws=ws,
            segments=left_segments,
            start_col=1,
            end_col=left_width
        )

    if right_width >= 1:
        _apply_segments_borders_and_bold_last_row(
            ws=ws,
            segments=right_segments,
            start_col=sep_col + 1,
            end_col=sep_col + right_width
        )

    wb.save(xlsx_path)


def _apply_full_border(ws, top, left, bottom, right):
    border_all = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    for r in range(top, bottom + 1):
        for c in range(left, right + 1):
            ws.cell(row=r, column=c).border = border_all


def _apply_segments_borders_and_bold_last_row(ws, segments, start_col, end_col):
    """
    对每个真实 sheet 范围加全边框，
    并将该 sheet 的最后一行整体加粗。
    """
    last_row_bold_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=True)

    for top, bottom in segments:
        if top > bottom:
            continue

        # 整个员工表真实区域加边框
        _apply_full_border(ws, top, start_col, bottom, end_col)

        # 最后一行加粗（通常是合计/最后一条）
        for c in range(start_col, end_col + 1):
            cell = ws.cell(row=bottom, column=c)
            cell.font = last_row_bold_font


# ========= 6) 主流程：选择文件 → 分组 → 合并 → 写出 → 样式 =========
def merge_salary_workbook(workbook_file: Path, output_file: Path) -> Path:
    file_path = Path(workbook_file).expanduser().resolve()
    output_path = Path(output_file).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        xls = pd.ExcelFile(file_path)
    except Exception as e:
        raise RuntimeError(f"无法打开文件：{e}") from e

    sheets = []
    for name in xls.sheet_names:
        df = pd.read_excel(file_path, sheet_name=name)
        sheets.append((name, df))

    # 分成左右两组
    group_left, group_right = split_by_rowcount_balance_ordered(sheets)

    # 生成最终 DataFrame（左右并排，中间空一列；各自已删 C 列）
    final_df, left_width, right_width, left_segments, right_segments = build_final_output_df(group_left, group_right)

    # 输出目录：所选文件所在目录
    final_df.to_excel(output_path, index=False, header=False)

    # 应用样式
    style_output_excel(
        output_path,
        left_width=left_width,
        right_width=right_width,
        left_segments=left_segments,
        right_segments=right_segments
    )

    print(f"✅ 合并并格式化完成：{output_path}")
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="把工资工作簿合并成双栏排版。")
    parser.add_argument("workbook_file", type=Path, help="工资工作簿")
    parser.add_argument("-o", "--output", type=Path, default=Path("工资表双栏合并.xlsx"), help="输出文件路径")
    args = parser.parse_args()

    output_path = merge_salary_workbook(args.workbook_file, args.output)
    print(f"已生成: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
