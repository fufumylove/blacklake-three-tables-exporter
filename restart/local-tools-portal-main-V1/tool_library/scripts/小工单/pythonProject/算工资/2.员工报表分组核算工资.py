from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl.styles import Alignment, Border, Font, Side


# ---------- Excel 格式（对齐 25-12 示例） ----------
FONT_NAME = "宋体"
FONT_SIZE = 11
THIN = Side(style="thin", color="000000")
BORDER_THIN = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
ALIGN_CENTER = Alignment(horizontal="center", vertical=None, wrap_text=False)
ALIGN_HEADER = Alignment(horizontal="center", vertical="top", wrap_text=False)


def apply_sheet_format(ws):
    """把工作表格式刷成 25-12 示例那种：宋体11、全表细边框、居中，表头+最后一行加粗。"""
    max_row = ws.max_row
    max_col = ws.max_column

    # 统一全表：字体、对齐、边框
    body_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=False)

    for r in range(1, max_row + 1):
        for c in range(1, max_col + 1):
            cell = ws.cell(r, c)
            cell.font = body_font
            cell.alignment = ALIGN_CENTER
            cell.border = BORDER_THIN

    # 表头（第1行）加粗 + 垂直 top
    header_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=True)
    for c in range(1, max_col + 1):
        cell = ws.cell(1, c)
        cell.font = header_font
        cell.alignment = ALIGN_HEADER
        cell.border = BORDER_THIN

    # 最后一行加粗（一般是“总和”那行）
    last_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=True)
    for c in range(1, max_col + 1):
        cell = ws.cell(max_row, c)
        cell.font = last_font
        cell.alignment = ALIGN_CENTER
        cell.border = BORDER_THIN


# ---------- 公式 ----------
def create_formula(row):
    """在每行的“工资”列写入公式：=E行*D行（按示例格式）"""
    row_number = int(row.name) + 2  # DataFrame 行号从 0 开始，Excel 从 2 行开始（第1行表头）
    return f"=E{row_number}*D{row_number}"


# 去除工序名称的重复后缀
def remove_column(df):
    names = df["产品名称"]
    df["工序名称"] = df["工序名称"].astype(str)
    for name in names:
        if isinstance(name, str):
            df["工序名称"] = df["工序名称"].str.replace(name, "", regex=False)
    df["工序名称"] = df["工序名称"].str.replace("-", "", regex=False)
    return df


def get_last_month():
    current_date = datetime.now()
    year = current_date.year - 1 if current_date.month == 1 else current_date.year
    month = 12 if current_date.month == 1 else current_date.month - 1
    return f"{str(year)[-2:]}-{month:02d}"


def set_time_price(department, employee):
    # 根据条件设置工资
    list1 = ["覃克梅", "陆建超", "廖启胜", "何云华"]
    list2 = ["熊茶香", "柯长菊"]

    if department == "针车组":
        if employee in list1:
            return 10
        elif employee in list2:
            return 7.5
        else:
            return 8
    else:
        return 0


# pandas 2.x 已移除 DataFrame.append / _append；用 concat 来追加行
def append_row(df: pd.DataFrame, row: dict) -> pd.DataFrame:
    return pd.concat([df, pd.DataFrame([row])], ignore_index=True)


def process_one_employee(department, df_employee, year_month) -> pd.DataFrame:
    """生成单个员工的输出 DataFrame（不负责写入）"""
    df_outfile = df_employee[["产品名称", "工序顺序", "工序名称", "良品数", "工资单价"]].copy()
    df_outfile.loc[:, "良品数"] = df_outfile["良品数"].astype(int)
    df_outfile.loc[:, "工资单价"] = df_outfile["工资单价"].astype(float)

    # 插入“考勤 / 计时”两行（按你原逻辑）
    kaoqing_row = {"工序顺序": "考勤", "工序名称": "考勤", "良品数": 0, "工资单价": 0}
    time_row = {"工序顺序": "计时", "工序名称": "计时", "良品数": 0, "工资单价": 0}
    df_outfile = append_row(df_outfile, kaoqing_row)
    df_outfile = append_row(df_outfile, time_row)

    # 添加计时单价
    df_outfile.loc[df_outfile["工序名称"] == "计时", "工资单价"] = set_time_price(
        department, df_employee["生产人员"].iloc[0]
    )

    df_outfile.reset_index(drop=True, inplace=True)

    # 工资公式列
    df_outfile["预计工资"] = df_outfile.apply(create_formula, axis=1)

    # 简化工序名称
    df_outfile = remove_column(df_outfile)

    # 添加最后“总和”行：良品数列写员工名，单价列写“总和:”
    employee = df_employee["生产人员"].iloc[0]
    sum_row = {"良品数": employee, "工资单价": "总和:"}
    df_outfile = append_row(df_outfile, sum_row)

    # 重命名列为示例的6列
    df_outfile.columns = ["产品", "工序", "名称", "良品数", "单价", "工资"]

    # 最后一行“工资”列写 SUM 公式
    df_outfile.at[len(df_outfile) - 1, "工资"] = f"=SUM(F2:F{len(df_outfile)})"

    return df_outfile


def process_sheet(department, df_department, writer, year_month):
    """按员工写入多个 sheet（每人一个 sheet）"""
    wrote_any = False
    for employee in df_department["生产人员"].dropna().unique():
        df_employee = df_department[df_department["生产人员"] == employee]
        if df_employee.empty:
            continue

        df_out = process_one_employee(department, df_employee, year_month)

        sheet_name = f"{employee} {year_month}"
        df_out.to_excel(writer, sheet_name=sheet_name, index=False)

        # openpyxl 样式
        ws = writer.book[sheet_name]
        apply_sheet_format(ws)
        wrote_any = True

    return wrote_any


def process_by_department(df, output_root: Path, year_month: str):
    """Generate an Excel file for each department based on their 合并工序和绩效."""
    df["部门名称"] = df["部门名称"].fillna("NA").replace("", "NA")

    new_folder_path = Path(output_root).expanduser().resolve() / f"报工表_{year_month}"
    new_folder_path.mkdir(parents=True, exist_ok=True)

    departments = df["部门名称"].unique()
    for department in departments:
        df_department = df[df["部门名称"] == department]

        if department == "NA":
            file_name = f"未知分组员工报工表_{year_month}.xlsx"
        else:
            file_name = f"{department}员工报工表_{year_month}.xlsx"

        file_path_new = new_folder_path / file_name

        with pd.ExcelWriter(file_path_new, engine="openpyxl") as writer:
            # 先写一个临时占位，防止异常时 workbook 无可见 sheet 无法保存
            pd.DataFrame(
                {"提示": [f"{department} {year_month} 生成中断，未写入员工sheet。"]}
            ).to_excel(writer, sheet_name="说明", index=False)

            wrote_any = False
            try:
                wrote_any = process_sheet(department, df_department, writer, year_month)
            finally:
                wb = writer.book
                # 如果成功写入了员工 sheet，就删除“说明”，并把默认打开页切到第一个员工页
                if wrote_any and "说明" in wb.sheetnames and len(wb.sheetnames) > 1:
                    wb.remove(wb["说明"])
                    wb.active = 0  # 第一个 sheet
                else:
                    wb.active = wb.sheetnames.index("说明") if "说明" in wb.sheetnames else 0

        print(f"已保存文件: {file_name}")
    return new_folder_path


def calculate_grouped_salary(report_file: Path, process_performance_file: Path, output_dir: Path) -> Path:
    report_path = Path(report_file).expanduser().resolve()
    process_path = Path(process_performance_file).expanduser().resolve()
    output_root = Path(output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    df = pd.read_excel(report_path)
    process_df = pd.read_excel(process_path)

    # 填充产品信息
    merge_df = pd.merge(
        df,
        process_df[["工序名称", "工资单价（元）", "产品编号", "产品名称"]],
        on="工序名称",
        how="left",
    )

    merge_df["产品编号_x"] = merge_df["产品编号_x"].fillna(merge_df["产品编号_y"])
    merge_df["产品名称_x"] = merge_df["产品名称_x"].fillna(merge_df["产品名称_y"])

    merge_df = merge_df.drop(columns=["产品编号_y", "产品名称_y"])
    merge_df = merge_df.rename(columns={"产品编号_x": "产品编号", "产品名称_x": "产品名称"})

    # 补全新增数据的单价
    merge_df["工资单价"] = merge_df["工资单价"].fillna(merge_df["工资单价（元）"])
    merge_df.drop(columns=["工资单价（元）"], inplace=True)

    # 填充缺失的工资单价为0（例如考勤）
    merge_df["工资单价"] = merge_df["工资单价"].fillna(0)

    last_month = get_last_month()

    return process_by_department(merge_df, output_root, last_month)


def main() -> int:
    parser = argparse.ArgumentParser(description="按部门分组核算工资并生成工作簿。")
    parser.add_argument("report_file", type=Path, help="员工报表文件")
    parser.add_argument("process_performance_file", type=Path, help="工序添加绩效文件")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("outputs"), help="输出目录")
    args = parser.parse_args()

    output_folder = calculate_grouped_salary(args.report_file, args.process_performance_file, args.output_dir)
    print(f"已生成目录: {output_folder}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
