from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd


# 将小工单的导出的员工报表简化，方便查看。
# 因为小工单绩效混乱，这里将单价和总价全部nan。
def get_last_month():
    current_date = datetime.now()
    year = current_date.year - 1 if current_date.month == 1 else current_date.year
    month = 12 if current_date.month == 1 else current_date.month - 1
    return f"{str(year)[-2:]}-{month:02d}"


def group_sum(df):
    # 分组并聚合
    result_df = df.groupby(['工序名称', '生产人员']).agg({
        '工单编号': lambda x: ', '.join(x.unique()),  # 合并不同的工单编号到一个列表
        '良品数': 'sum',  # 良品数求和
        '产品编号': 'first',  # 以下列选择分组中的第一个值
        '审批状态': 'first',
        '产品名称': 'first',
        '工序编号': 'first',
        '部门名称': 'first',
        '工资单价': 'first',
        # '工序顺序': 'first'
    }).reset_index()
    # 添加工序顺序列并填充NaN
    result_df['工序顺序'] = np.nan
    result_df['预计工资'] = np.nan
    # result_df['工资单价'] = np.nan

    return result_df


def _coalesce_columns(df: pd.DataFrame, target: str, candidates: list[str]) -> pd.DataFrame:
    available = [column for column in candidates if column in df.columns]
    if not available:
        return df

    merged = None
    for column in available:
        series = df[column]
        merged = series if merged is None else merged.fillna(series)

    df[target] = merged
    drop_columns = [column for column in available if column != target]
    if drop_columns:
        df = df.drop(columns=drop_columns)
    return df


def simplify_employee_report(report_file: Path, process_performance_file: Path, output_dir: Path) -> list[Path]:
    report_path = Path(report_file).expanduser().resolve()
    process_path = Path(process_performance_file).expanduser().resolve()
    output_path = Path(output_dir).expanduser().resolve()
    output_path.mkdir(parents=True, exist_ok=True)

    process_df = pd.read_excel(process_path)
    df = pd.read_excel(report_path)
    # 删除列
    columns_to_drop = ['子工艺路线', '审批人', '序号', '任务计划数', '达标率', '预计工资', '工资单价']
    for col in columns_to_drop:
        if col in df.columns:
            df.drop(col, axis=1, inplace=True)

    merge_df = pd.merge(df, process_df[['工序名称', '工序编号', '工资单价（元）']], on='工序名称', how='left')
    merge_df = _coalesce_columns(merge_df, "工序编号", ["工序编号", "工序编号_x", "工序编号_y"])
    merge_df = _coalesce_columns(merge_df, "工资单价", ["工资单价", "工资单价（元）"])
    merge_file = output_path / "merge.xlsx"
    merge_df.to_excel(merge_file, index=False)

    df_sum = group_sum(merge_df)
    columns_list = ['工单编号', '产品编号', '产品名称',
                     '工序顺序', '工序编号', '工序名称',
                     '良品数', '工资单价', '预计工资',
                     '生产人员', '部门名称', '审批状态']
    df_sum = df_sum[columns_list]
    # df_sum.to_excel("sum.xlsx", index=False)
    df_sum['工序顺序'] = df_sum['工序编号'].apply(
        lambda x: x.split('-')[-1] if isinstance(x, str) else None
    )

    sorted_df = df_sum.sort_values(by=['产品名称', '工序顺序'])
    last_month = get_last_month()

    # 保存合并后的DataFrame到Excel文件，确保文件名包含扩展名
    summary_file = output_path / f"update_{last_month}报工.xlsx"
    sorted_df.to_excel(summary_file, index=False)
    return [merge_file, summary_file]


def main() -> int:
    parser = argparse.ArgumentParser(description="简化员工报表并输出报工文件。")
    parser.add_argument("report_file", type=Path, help="员工报表文件")
    parser.add_argument("process_performance_file", type=Path, help="工序添加绩效文件")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("outputs"), help="输出目录")
    args = parser.parse_args()

    outputs = simplify_employee_report(args.report_file, args.process_performance_file, args.output_dir)
    for path in outputs:
        print(f"已生成: {path}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

