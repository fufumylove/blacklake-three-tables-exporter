from __future__ import annotations

import argparse
import re
from difflib import get_close_matches
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import PatternFill
from openpyxl.styles import Alignment, Border, Font, Side


NAME_ALIASES = {
    "包装.吹灰": "包装+吹灰",
    "过针检": "过检针",
    "套PE袋": "套袋",
    "袋口车主拉链": "袋车主拉链",
    "装箱打箱": "装箱+打箱",
}
OVERRIDE_KEY_SEPARATOR = "|||"
FONT_NAME = "宋体"
FONT_SIZE = 11
THIN = Side(style="thin", color="000000")
BORDER_THIN = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
ALIGN_CENTER = Alignment(horizontal="center", vertical=None, wrap_text=False)
ALIGN_HEADER = Alignment(horizontal="center", vertical="top", wrap_text=False)
CUTTING_DEPARTMENT_NAME = "裁剪部"
CUTTING_DETAIL_SHEET_NAME = "裁剪明细底表"
CUTTING_DETAIL_COLUMNS = [
    "合同号",
    "产品编号",
    "产品名称",
    "工序顺序",
    "工序编号",
    "工序名称",
    "良品数",
    "工资单价",
    "工资",
    "生产人员",
]
CUTTING_DETAIL_WIDTHS = {
    "A": 23,
    "B": 14,
    "C": 28,
    "D": 13,
    "E": 13,
    "F": 44,
    "G": 12,
    "H": 13,
    "I": 13,
    "J": 13,
}
EDITABLE_DEPARTMENT_CONFIG = {
    "针车组": {"key": "needle", "label": "针车"},
    "包装部": {"key": "packing", "label": "包装"},
}


def normalize_text(value: object) -> str:
    if pd.isna(value):
        return ""

    text = str(value).strip()
    text = text.replace("\u3000", " ")
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"\s+", " ", text)

    for old, new in NAME_ALIASES.items():
        text = text.replace(old, new)

    return text


def extract_product_code(process_code: object) -> str:
    text = normalize_text(process_code)
    if "-" not in text:
        return text
    return text.rsplit("-", 1)[0]


def build_override_key(product_code: object, process_name: object) -> str:
    return f"{normalize_text(product_code)}{OVERRIDE_KEY_SEPARATOR}{normalize_text(process_name)}"


def format_price_list(series: pd.Series) -> str:
    values: list[str] = []
    for value in series.dropna().tolist():
        try:
            number = float(value)
        except (TypeError, ValueError):
            values.append(str(value))
            continue

        if number.is_integer():
            values.append(str(int(number)))
        else:
            values.append(f"{number:.6g}")

    return ", ".join(dict.fromkeys(values))


def format_unique_text_list(series: pd.Series) -> str:
    values = [
        normalize_text(value)
        for value in series.dropna().tolist()
        if normalize_text(value)
    ]
    return "、".join(dict.fromkeys(values))


def build_report_process_code(product_code: object, process_order: object) -> str:
    product = normalize_text(product_code)
    order = normalize_text(process_order)
    if product and order:
        return f"{product}-{order}"
    return product or order


def choose_preferred_performance_row(group: pd.DataFrame) -> tuple[pd.Series, str]:
    group = group.copy()
    non_zero = group[group["工资单价（元）"].fillna(0) != 0]
    candidate_group = non_zero if not non_zero.empty else group

    sort_columns: list[str] = []
    ascending: list[bool] = []
    if candidate_group["更新时间_dt"].notna().any():
        sort_columns.append("更新时间_dt")
        ascending.append(False)
    if "序号" in candidate_group.columns:
        sort_columns.append("序号")
        ascending.append(False)

    if sort_columns:
        preferred = candidate_group.sort_values(
            sort_columns,
            ascending=ascending,
            na_position="last",
        ).iloc[0]
    else:
        preferred = candidate_group.iloc[0]

    price_set = {
        round(float(value), 6)
        for value in group["工资单价（元）"].dropna().tolist()
    }
    non_zero_price_set = {value for value in price_set if value != 0}

    if len(group) == 1:
        note = "唯一配置"
    elif len(price_set) == 1:
        note = "重复配置但单价一致，保留最新一条"
    elif len(non_zero_price_set) == 1 and 0 in price_set:
        note = "重复配置同时存在 0 和非 0 单价，优先保留非 0 单价"
    else:
        note = "重复配置存在多个单价，已优先保留最新记录，请人工复核"

    return preferred, note


def prepare_process_dataframe(path: Path) -> pd.DataFrame:
    process_df = pd.read_excel(path)
    process_df["产品编号"] = process_df["工序编号"].map(extract_product_code)
    process_df["规范化工序名称"] = process_df["工序名称"].map(normalize_text)
    return process_df


def prepare_performance_dataframe(path: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    performance_df = pd.read_excel(path)
    performance_df["产品编号"] = performance_df["产品编号"].map(normalize_text)
    performance_df["规范化工序名称"] = performance_df["工序名称"].map(normalize_text)
    performance_df["工资单价（元）"] = pd.to_numeric(
        performance_df["工资单价（元）"],
        errors="coerce",
    )
    performance_df["更新时间_dt"] = pd.to_datetime(
        performance_df["更新时间"],
        errors="coerce",
    )

    resolved_rows: list[dict[str, object]] = []
    duplicate_rows: list[dict[str, object]] = []

    key_columns = ["产品编号", "规范化工序名称"]
    for (_, _), group in performance_df.groupby(key_columns, dropna=False, sort=True):
        preferred, note = choose_preferred_performance_row(group)

        resolved_rows.append(
            {
                "产品编号": preferred["产品编号"],
                "产品名称": preferred["产品名称"],
                "绩效工序名称": preferred["工序名称"],
                "规范化工序名称": preferred["规范化工序名称"],
                "工资单价（元）": preferred["工资单价（元）"],
                "绩效配置行数": len(group),
                "绩效单价候选": format_price_list(group["工资单价（元）"]),
                "绩效处理说明": note,
                "绩效更新时间": preferred.get("更新时间"),
            }
        )

        if len(group) > 1:
            duplicate_rows.append(
                {
                    "产品编号": preferred["产品编号"],
                    "产品名称": preferred["产品名称"],
                    "规范化工序名称": preferred["规范化工序名称"],
                    "原始绩效工序名称": " | ".join(
                        dict.fromkeys(group["工序名称"].astype(str).tolist())
                    ),
                    "重复条数": len(group),
                    "单价候选": format_price_list(group["工资单价（元）"]),
                    "保留单价": preferred["工资单价（元）"],
                    "处理说明": note,
                }
            )

    resolved_df = pd.DataFrame(resolved_rows)
    duplicate_df = pd.DataFrame(duplicate_rows)
    return resolved_df, duplicate_df


def classify_unmatched_reason(
    product_code: str,
    existing_product_codes: set[str],
) -> str:
    if re.search(r"[\u4e00-\u9fff]", product_code):
        return "工序编号前段包含中文，产品编号提取结果可疑"
    if product_code not in existing_product_codes:
        return "绩效表缺少该产品编号"
    return "该产品下缺少对应工序配置"


def build_nearest_suggestion_map(performance_df: pd.DataFrame) -> dict[str, list[str]]:
    suggestions: dict[str, list[str]] = {}
    for product_code, group in performance_df.groupby("产品编号", sort=False):
        suggestions[product_code] = group["规范化工序名称"].dropna().astype(str).tolist()
    return suggestions


def find_closest_process_name(
    product_code: str,
    normalized_name: str,
    suggestion_map: dict[str, list[str]],
) -> str:
    candidates = suggestion_map.get(product_code, [])
    if not candidates:
        return ""

    matches = get_close_matches(normalized_name, candidates, n=1, cutoff=0.55)
    return matches[0] if matches else ""


def build_process_summary(
    process_df: pd.DataFrame,
    result_df: pd.DataFrame,
    duplicate_df: pd.DataFrame,
    performance_resolved_df: pd.DataFrame,
) -> pd.DataFrame:
    total_count = len(process_df)
    matched_count = int((result_df["匹配状态"] == "已匹配").sum())
    unmatched_count = total_count - matched_count
    match_rate = matched_count / total_count if total_count else 0

    rows = [
        ("工序表总行数", total_count),
        ("匹配成功行数", matched_count),
        ("未匹配行数", unmatched_count),
        ("匹配成功率", f"{match_rate:.2%}"),
        ("绩效去重后可用配置数", len(performance_resolved_df)),
        ("绩效重复键数量", len(duplicate_df)),
    ]
    return pd.DataFrame(rows, columns=["项目", "结果"])


def build_process_match_result(
    process_file: Path,
    performance_file: Path,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    process_df = prepare_process_dataframe(process_file)
    performance_resolved_df, duplicate_df = prepare_performance_dataframe(
        performance_file
    )

    result_df = process_df.merge(
        performance_resolved_df,
        on=["产品编号", "规范化工序名称"],
        how="left",
    )
    result_df["匹配状态"] = result_df["工资单价（元）"].apply(
        lambda value: "已匹配" if pd.notna(value) else "未匹配"
    )

    product_code_set = set(performance_resolved_df["产品编号"].astype(str))
    suggestion_map = build_nearest_suggestion_map(performance_resolved_df)
    result_df["未匹配原因"] = ""
    result_df["相近绩效工序建议"] = ""

    unmatched_mask = result_df["匹配状态"] == "未匹配"
    result_df.loc[unmatched_mask, "未匹配原因"] = result_df.loc[unmatched_mask].apply(
        lambda row: classify_unmatched_reason(
            product_code=row["产品编号"],
            existing_product_codes=product_code_set,
        ),
        axis=1,
    )
    result_df.loc[unmatched_mask, "相近绩效工序建议"] = result_df.loc[
        unmatched_mask
    ].apply(
        lambda row: find_closest_process_name(
            product_code=row["产品编号"],
            normalized_name=row["规范化工序名称"],
            suggestion_map=suggestion_map,
        ),
        axis=1,
    )

    result_columns = list(process_df.columns) + [
        "产品名称",
        "绩效工序名称",
        "工资单价（元）",
        "匹配状态",
        "未匹配原因",
        "相近绩效工序建议",
        "绩效配置行数",
        "绩效单价候选",
        "绩效处理说明",
        "绩效更新时间",
    ]
    result_df = result_df[result_columns]
    unmatched_df = result_df[result_df["匹配状态"] == "未匹配"].copy()
    summary_df = build_process_summary(
        process_df,
        result_df,
        duplicate_df,
        performance_resolved_df,
    )
    return (
        summary_df,
        result_df,
        unmatched_df,
        duplicate_df,
        performance_resolved_df,
    )


def load_report_df(path: Path) -> pd.DataFrame:
    report_df = pd.read_excel(path)
    report_df["产品编号_norm"] = report_df["产品编号"].map(normalize_text)
    report_df["工序名称_norm"] = report_df["工序名称"].map(normalize_text)
    report_df["报表工资单价"] = pd.to_numeric(report_df["工资单价"], errors="coerce")
    report_df["报表预计工资"] = pd.to_numeric(report_df["预计工资"], errors="coerce")
    return report_df


def build_mapping_lookup(process_result_df: pd.DataFrame) -> pd.DataFrame:
    process_lookup_df = process_result_df.copy()
    process_lookup_df["产品编号_norm"] = process_lookup_df["产品编号"].map(normalize_text)
    process_lookup_df["工序名称_norm"] = process_lookup_df["工序名称"].map(normalize_text)
    process_lookup_df = (
        process_lookup_df[
            [
                "产品编号_norm",
                "工序名称_norm",
                "工序编号",
            ]
        ]
        .drop_duplicates(
            subset=["产品编号_norm", "工序名称_norm"],
            keep="first",
        )
        .rename(columns={"工序编号": "工序文件工序编号"})
    )

    mapping_df = process_result_df[process_result_df["匹配状态"] == "已匹配"].copy()
    mapping_df["产品编号_norm"] = mapping_df["产品编号"].map(normalize_text)
    mapping_df["工序名称_norm"] = mapping_df["工序名称"].map(normalize_text)

    keep_columns = [
        "产品编号_norm",
        "工序名称_norm",
        "产品编号",
        "产品名称",
        "工序编号",
        "工序名称",
        "绩效工序名称",
        "工资单价（元）",
    ]
    mapping_df = mapping_df[keep_columns].drop_duplicates(
        subset=["产品编号_norm", "工序名称_norm"],
        keep="first",
    )
    mapping_df = mapping_df.rename(
        columns={
            "产品编号": "配置产品编号",
            "产品名称": "配置产品名称",
            "工序编号": "匹配工序编号",
            "工序名称": "匹配工序名称",
            "绩效工序名称": "配置工序名称",
            "工资单价（元）": "配置工资单价（元）",
        }
    )
    return process_lookup_df.merge(
        mapping_df,
        on=["产品编号_norm", "工序名称_norm"],
        how="left",
    )


def compare_price(row: pd.Series) -> str:
    config_price = row.get("配置工资单价（元）")
    report_price = row.get("报表工资单价")

    if pd.isna(config_price):
        return "未匹配"
    if pd.isna(report_price):
        return "报表缺单价"
    if round(float(config_price), 6) == round(float(report_price), 6):
        return "一致"
    return "不一致"


def extract_process_order(process_code: object) -> str:
    text = normalize_text(process_code)
    if "-" not in text:
        return ""
    return text.rsplit("-", 1)[-1]


def build_report_detail_df(report_df: pd.DataFrame, mapping_df: pd.DataFrame) -> pd.DataFrame:
    detail_df = report_df.merge(
        mapping_df,
        on=["产品编号_norm", "工序名称_norm"],
        how="left",
    )

    detail_df["匹配状态"] = detail_df["匹配工序编号"].apply(
        lambda value: "已匹配" if pd.notna(value) else "未匹配"
    )
    detail_df["配置工资单价（元）"] = pd.to_numeric(
        detail_df["配置工资单价（元）"],
        errors="coerce",
    )
    detail_df["工资单价是否一致"] = detail_df.apply(compare_price, axis=1)
    detail_df["按配置计算预计工资"] = (
        detail_df["良品数"] * detail_df["配置工资单价（元）"]
    ).round(6)
    detail_df["预计工资差额"] = (
        detail_df["按配置计算预计工资"] - detail_df["报表预计工资"]
    ).round(6)
    detail_df["工资单价来源"] = detail_df["匹配状态"].map(
        lambda status: "配置单价" if status == "已匹配" else ""
    )
    detail_df["补价键"] = detail_df.apply(
        lambda row: build_override_key(row["产品编号"], row["工序名称"]),
        axis=1,
    )
    return detail_df


def parse_temporary_price(value: object) -> float | None:
    if value is None or value == "":
        return None

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None

    if number < 0:
        return None
    return round(number, 6)


def apply_temporary_price_overrides(
    detail_df: pd.DataFrame,
    override_prices: dict[str, object] | None = None,
) -> pd.DataFrame:
    detail_df = detail_df.copy()
    normalized_overrides = {
        str(key): price
        for key, value in (override_prices or {}).items()
        if (price := parse_temporary_price(value)) is not None
    }
    if not normalized_overrides:
        return detail_df

    override_mask = (
        (detail_df["匹配状态"] == "未匹配")
        & detail_df["补价键"].isin(normalized_overrides)
    )
    if not override_mask.any():
        return detail_df

    detail_df.loc[override_mask, "配置产品名称"] = detail_df.loc[
        override_mask, "产品名称"
    ]
    detail_df.loc[override_mask, "匹配工序名称"] = detail_df.loc[
        override_mask, "工序名称"
    ]
    detail_df.loc[override_mask, "配置工序名称"] = detail_df.loc[
        override_mask, "工序名称"
    ]
    detail_df.loc[override_mask, "匹配工序编号"] = detail_df.loc[
        override_mask, "工序文件工序编号"
    ].fillna("")
    detail_df.loc[override_mask, "配置工资单价（元）"] = detail_df.loc[
        override_mask, "补价键"
    ].map(normalized_overrides)
    detail_df.loc[override_mask, "匹配状态"] = "已匹配"
    detail_df.loc[override_mask, "工资单价来源"] = "本次网页补价"

    detail_df["配置工资单价（元）"] = pd.to_numeric(
        detail_df["配置工资单价（元）"],
        errors="coerce",
    )
    detail_df["工资单价是否一致"] = detail_df.apply(compare_price, axis=1)
    detail_df["按配置计算预计工资"] = (
        pd.to_numeric(detail_df["良品数"], errors="coerce").fillna(0)
        * detail_df["配置工资单价（元）"]
    ).round(6)
    detail_df["预计工资差额"] = (
        detail_df["按配置计算预计工资"] - detail_df["报表预计工资"]
    ).round(6)
    return detail_df


def build_unmatched_override_rows(
    detail_df: pd.DataFrame,
    override_prices: dict[str, object] | None = None,
) -> pd.DataFrame:
    unmatched_df = detail_df[detail_df["匹配状态"] == "未匹配"].copy()
    if unmatched_df.empty:
        return pd.DataFrame(
            columns=[
                "补价键",
                "产品编号",
                "工序名称",
                "工序编号",
                "未匹配次数",
                "本次补充工价",
            ]
        )

    applied_prices = {
        str(key): price
        for key, value in (override_prices or {}).items()
        if (price := parse_temporary_price(value)) is not None
    }
    rows: list[dict[str, object]] = []

    for override_key, group in unmatched_df.groupby("补价键", sort=False):
        rows.append(
            {
                "补价键": override_key,
                "产品编号": group["产品编号"].iloc[0],
                "工序名称": group["工序名称"].iloc[0],
                "工序编号": format_unique_text_list(
                    group["工序文件工序编号"].fillna("").where(
                        group["工序文件工序编号"].notna(),
                        group.apply(
                            lambda row: build_report_process_code(
                                row.get("产品编号", ""),
                                row.get("工序顺序", ""),
                            ),
                            axis=1,
                        ),
                    )
                ),
                "未匹配次数": len(group),
                "本次补充工价": applied_prices.get(str(override_key), ""),
            }
        )

    return pd.DataFrame(rows)


def build_accounting_base_df(detail_df: pd.DataFrame) -> pd.DataFrame:
    matched_df = detail_df[detail_df["配置工资单价（元）"].notna()].copy()
    matched_df["核算产品名称"] = matched_df["产品名称"].combine_first(
        matched_df["配置产品名称"]
    )
    matched_df["核算工序顺序"] = matched_df["匹配工序编号"].map(extract_process_order)
    matched_df["核算工序顺序"] = matched_df["核算工序顺序"].replace("", pd.NA)
    matched_df["核算工序顺序"] = matched_df["核算工序顺序"].fillna(
        matched_df["工序顺序"]
    )
    matched_df["核算工资单价"] = matched_df["配置工资单价（元）"]
    matched_df["核算预计工资"] = (
        matched_df["良品数"] * matched_df["核算工资单价"]
    ).round(6)
    matched_df["工资单价来源"] = matched_df["工资单价来源"].replace("", "配置单价")

    accounting_df = matched_df[
        [
            "工单编号",
            "产品编号",
            "核算产品名称",
            "核算工序顺序",
            "匹配工序编号",
            "工序名称",
            "良品数",
            "核算工资单价",
            "核算预计工资",
            "生产人员",
            "部门名称",
            "审批状态",
            "报工创建时间",
            "工资单价来源",
            "报表工资单价",
            "报表预计工资",
            "工资单价是否一致",
        ]
    ].copy()

    return accounting_df.rename(
        columns={
            "核算产品名称": "产品名称",
            "核算工序顺序": "工序顺序",
            "匹配工序编号": "工序编号",
            "核算工资单价": "工资单价",
            "核算预计工资": "预计工资",
        }
    )


def build_report_summary_df(detail_df: pd.DataFrame, accounting_df: pd.DataFrame) -> pd.DataFrame:
    total_count = len(detail_df)
    matched_count = int((detail_df["匹配状态"] == "已匹配").sum())
    unmatched_count = total_count - matched_count
    matched_rate = matched_count / total_count if total_count else 0

    rows = [
        ("生产报表总行数", total_count),
        ("匹配成功行数", matched_count),
        ("未匹配行数", unmatched_count),
        ("匹配成功率", f"{matched_rate:.2%}"),
        ("核算默认单价来源", "配置单价"),
        ("本次网页补价行数", int((detail_df["工资单价来源"] == "本次网页补价").sum())),
        ("工资单价一致行数", int((detail_df["工资单价是否一致"] == "一致").sum())),
        ("工资单价不一致行数", int((detail_df["工资单价是否一致"] == "不一致").sum())),
        ("可用于核算底表行数", len(accounting_df)),
    ]
    return pd.DataFrame(rows, columns=["项目", "结果"])


def build_unmatched_notice(unmatched_df: pd.DataFrame) -> str:
    rows = [
        "工具：工资核算",
        "状态：需要补充确认",
        "",
        "先看这里：",
        f"生产报表有 {len(unmatched_df)} 行没有匹配到对应的工序和绩效工价。",
        "这些行暂时不能直接参与工资核算，需要先确认工序名称、产品编号或工价配置。",
        "",
        "优先检查：",
        "- 生产报表里的工序名称是否和工序文件里的名称完全一致。",
        "- 对应产品编号是否写错、少写或用了不同叫法。",
        "- 绩效工资配置里是否漏维护了这道工序的工价。",
        "- 如果网页提示可以临时补价，可以先在网页里补本次工价后继续核算。",
        "",
        "前 20 条未匹配项目：",
    ]

    preview_df = (
        unmatched_df[["产品编号", "产品名称", "工序名称"]]
        .drop_duplicates()
        .head(20)
    )
    for row in preview_df.itertuples(index=False):
        rows.append(f"- {row.产品编号} | {row.产品名称} | {row.工序名称}")

    if len(unmatched_df[["产品编号", "产品名称", "工序名称"]].drop_duplicates()) > len(preview_df):
        rows.append("- 其余未匹配项请打开结果工作簿，查看“生产报表未匹配”sheet。")

    rows.append("")

    return "\n".join(rows)


def write_combined_output(
    output_path: Path,
    process_summary_df: pd.DataFrame,
    process_result_df: pd.DataFrame,
    process_unmatched_df: pd.DataFrame,
    duplicate_df: pd.DataFrame,
    report_summary_df: pd.DataFrame,
    detail_df: pd.DataFrame,
    accounting_df: pd.DataFrame,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    report_unmatched_df = detail_df[detail_df["匹配状态"] == "未匹配"].copy()
    report_mismatch_df = detail_df[detail_df["工资单价是否一致"] == "不一致"].copy()

    detail_output_df = detail_df[
        [
            "序号",
            "工序名称",
            "报工创建时间",
            "生产人员",
            "工序顺序",
            "子工艺路线",
            "审批人",
            "审批状态",
            "产品编号",
            "产品名称",
            "任务计划数",
            "良品数",
            "报表工资单价",
            "报表预计工资",
            "工单编号",
            "部门名称",
            "达标率",
            "发货数量",
            "退货数量",
            "未清数量",
            "匹配状态",
            "匹配工序编号",
            "配置产品名称",
            "配置工序名称",
            "配置工资单价（元）",
            "工资单价来源",
            "按配置计算预计工资",
            "工资单价是否一致",
            "预计工资差额",
        ]
    ].copy()

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        process_summary_df.to_excel(writer, sheet_name="工序绩效统计", index=False)
        process_result_df.to_excel(writer, sheet_name="工序绩效匹配结果", index=False)
        process_unmatched_df.to_excel(writer, sheet_name="工序绩效未匹配", index=False)
        if duplicate_df.empty:
            pd.DataFrame([{"提示": "绩效表没有重复配置键。"}]).to_excel(
                writer,
                sheet_name="工序绩效重复配置",
                index=False,
            )
        else:
            duplicate_df.to_excel(writer, sheet_name="工序绩效重复配置", index=False)

        report_summary_df.to_excel(writer, sheet_name="生产报表统计", index=False)
        detail_output_df.to_excel(writer, sheet_name="生产报表匹配明细", index=False)
        accounting_df.to_excel(writer, sheet_name="核算底表", index=False)
        report_unmatched_df.to_excel(writer, sheet_name="生产报表未匹配", index=False)
        report_mismatch_df.to_excel(writer, sheet_name="生产报表单价不一致", index=False)

    return output_path


def apply_sheet_format(ws) -> None:
    max_row = ws.max_row
    max_col = ws.max_column

    body_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=False)
    header_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=True)
    last_font = Font(name=FONT_NAME, size=FONT_SIZE, bold=True)

    for r in range(1, max_row + 1):
        for c in range(1, max_col + 1):
            cell = ws.cell(r, c)
            cell.font = body_font
            cell.alignment = ALIGN_CENTER
            cell.border = BORDER_THIN

    for c in range(1, max_col + 1):
        cell = ws.cell(1, c)
        cell.font = header_font
        cell.alignment = ALIGN_HEADER
        cell.border = BORDER_THIN

    for c in range(1, max_col + 1):
        cell = ws.cell(max_row, c)
        cell.font = last_font
        cell.alignment = ALIGN_CENTER
        cell.border = BORDER_THIN


def append_salary_row(df: pd.DataFrame, row: dict[str, object]) -> pd.DataFrame:
    return pd.concat([df, pd.DataFrame([row])], ignore_index=True)


def set_time_price(department: str, employee: str) -> float:
    high_rate_employees = {"覃克梅", "陆建超", "廖启胜", "何云华"}
    mid_rate_employees = {"熊茶香", "柯长菊"}

    if department == "针车组":
        if employee in high_rate_employees:
            return 10
        if employee in mid_rate_employees:
            return 7.5
        return 8
    return 0


def simplify_process_name(product_name: object, process_name: object) -> str:
    text = "" if pd.isna(process_name) else str(process_name)
    product = "" if pd.isna(product_name) else str(product_name)

    if product:
        text = text.replace(product, "")

    text = re.sub(r"\s+", " ", text)
    text = text.strip().strip("-").strip()
    return text


def format_quantity(value: object) -> object:
    if pd.isna(value):
        return 0

    number = float(value)
    if number.is_integer():
        return int(number)
    return round(number, 4)


def parse_number(value: object, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if pd.isna(number):
        return default
    return number


def normalize_process_rows(process_rows: list[dict[str, object]]) -> pd.DataFrame:
    normalized_rows: list[dict[str, object]] = []
    for row in process_rows:
        normalized_rows.append(
            {
                "产品名称": row.get("产品名称", ""),
                "工序顺序": row.get("工序顺序", ""),
                "工序名称": row.get("工序名称", ""),
                "良品数": format_quantity(parse_number(row.get("良品数"), 0.0)),
                "工资单价": round(parse_number(row.get("工资单价"), 0.0), 6),
            }
        )
    return pd.DataFrame(
        normalized_rows,
        columns=["产品名称", "工序顺序", "工序名称", "良品数", "工资单价"],
    )


def merge_process_rows(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df.copy()

    merged_df = df.copy()
    merged_df["原始顺序"] = range(len(merged_df))
    merged_df["良品数"] = pd.to_numeric(merged_df["良品数"], errors="coerce").fillna(0.0)
    merged_df["工资单价"] = pd.to_numeric(merged_df["工资单价"], errors="coerce").fillna(0.0)

    merged_df = (
        merged_df.groupby(
            ["产品名称", "工序顺序", "工序名称", "工资单价"],
            as_index=False,
            dropna=False,
        )
        .agg({"良品数": "sum", "原始顺序": "min"})
        .sort_values(["原始顺序", "产品名称", "工序顺序"], kind="stable")
    )
    merged_df["良品数"] = merged_df["良品数"].map(format_quantity)
    merged_df = merged_df.drop(columns=["原始顺序"]).reset_index(drop=True)
    return merged_df[["产品名称", "工序顺序", "工序名称", "良品数", "工资单价"]]


def build_report_period(df: pd.DataFrame) -> str:
    dates = pd.to_datetime(df["报工创建时间"], errors="coerce").dropna()
    if dates.empty:
        return "未知月份"

    periods = sorted({date.strftime("%y-%m") for date in dates})
    if len(periods) == 1:
        return periods[0]
    return f"{periods[0]}至{periods[-1]}"


def build_employee_sheet_frame(
    *,
    employee: str,
    department: str,
    process_rows: list[dict[str, object]],
    attendance_qty: object = 0,
    attendance_price: object = 0,
    time_qty: object = 0,
    time_price: object | None = None,
    subsidy_qty: object = 0,
    subsidy_price: object = 0,
    subsidy_label: object = "补贴",
) -> tuple[pd.DataFrame, float]:
    df_out = merge_process_rows(normalize_process_rows(process_rows))
    df_out["工序名称"] = df_out.apply(
        lambda row: simplify_process_name(row["产品名称"], row["工序名称"]),
        axis=1,
    )

    df_out = append_salary_row(
        df_out,
        {
            "工序顺序": "考勤",
            "工序名称": "考勤",
            "良品数": format_quantity(parse_number(attendance_qty, 0.0)),
            "工资单价": round(parse_number(attendance_price, 0.0), 6),
        },
    )
    df_out = append_salary_row(
        df_out,
        {
            "工序顺序": "计时",
            "工序名称": "计时",
            "良品数": format_quantity(parse_number(time_qty, 0.0)),
            "工资单价": round(
                parse_number(
                    time_price,
                    set_time_price(department, employee),
                ),
                6,
            ),
        },
    )

    total_piece_wage = float(
        (
            pd.to_numeric(df_out["良品数"], errors="coerce").fillna(0)
            * pd.to_numeric(df_out["工资单价"], errors="coerce").fillna(0)
        ).sum()
    )

    subsidy_qty_value = parse_number(subsidy_qty, 0.0)
    subsidy_price_value = round(parse_number(subsidy_price, 0.0), 6)
    subsidy_label_text = normalize_text(subsidy_label) or "补贴"
    if subsidy_qty_value or subsidy_price_value:
        df_out = append_salary_row(
            df_out,
            {
                "工序顺序": subsidy_label_text,
                "工序名称": subsidy_label_text,
                "良品数": format_quantity(subsidy_qty_value),
                "工资单价": subsidy_price_value,
            },
        )

    df_out = df_out.reset_index(drop=True)
    df_out["预计工资"] = ""

    for index in range(len(df_out)):
        excel_row = index + 2
        df_out.at[index, "预计工资"] = f"=D{excel_row}*E{excel_row}"

    df_out = append_salary_row(
        df_out,
        {"良品数": employee, "工资单价": "总和:"},
    )
    df_out.columns = ["产品", "工序", "名称", "良品数", "单价", "工资"]
    df_out.at[len(df_out) - 1, "工资"] = f"=SUM(F2:F{len(df_out)})"

    return df_out, round(total_piece_wage, 2)


def build_employee_sheet(department: str, df_employee: pd.DataFrame) -> tuple[pd.DataFrame, float]:
    df_employee = df_employee.copy()
    df_employee["排序工序"] = df_employee["工序顺序"].astype(str)
    df_employee["报工创建时间"] = pd.to_datetime(df_employee["报工创建时间"], errors="coerce")
    df_employee = df_employee.sort_values(
        by=["产品名称", "排序工序", "报工创建时间"],
        ascending=[True, True, True],
        na_position="last",
    )

    process_rows = (
        df_employee[["产品名称", "工序顺序", "工序名称", "良品数", "工资单价"]]
        .to_dict(orient="records")
    )
    employee = str(df_employee["生产人员"].iloc[0])
    return build_employee_sheet_frame(
        employee=employee,
        department=department,
        process_rows=process_rows,
        attendance_qty=0,
        attendance_price=0,
        time_qty=0,
        time_price=set_time_price(department, employee),
        subsidy_qty=0,
        subsidy_price=0,
    )


def safe_sheet_name(name: str) -> str:
    invalid_chars = ['\\', '/', '*', '?', ':', '[', ']']
    result = name
    for char in invalid_chars:
        result = result.replace(char, " ")
    return result[:31]


def quoted_sheet_ref(sheet_name: str) -> str:
    return sheet_name.replace("'", "''")


def build_summary_rows(employee_meta: list[dict[str, object]]) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for item in employee_meta:
        rows.append(
            {
                "员工": item["employee"],
                "部门": item["department"],
                "当前计件工资": f"='{quoted_sheet_ref(str(item['sheet_name']))}'!F{item['total_row']}",
                "当前计件工资(静态值)": item["piece_total"],
            }
        )
    return pd.DataFrame(rows)


def write_department_workbook(
    department: str,
    df_department: pd.DataFrame,
    period_text: str,
    output_dir: Path,
) -> Path:
    file_name = f"{department}员工工资表_{period_text}.xlsx"
    output_path = output_dir / file_name

    employee_sheet_names: list[str] = []

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        for employee in sorted(df_department["生产人员"].dropna().astype(str).unique()):
            df_employee = df_department[df_department["生产人员"].astype(str) == employee]
            if df_employee.empty:
                continue

            sheet_df, _piece_total = build_employee_sheet(department, df_employee)
            sheet_name = safe_sheet_name(f"{employee} {period_text}")
            sheet_df.to_excel(writer, sheet_name=sheet_name, index=False)
            employee_sheet_names.append(sheet_name)

        if not employee_sheet_names:
            pd.DataFrame([{"提示": "当前部门没有可生成的员工工资数据。"}]).to_excel(
                writer,
                sheet_name="说明",
                index=False,
            )

        workbook = writer.book
        for sheet_name in workbook.sheetnames:
            apply_sheet_format(workbook[sheet_name])

        default_sheet = employee_sheet_names[0] if employee_sheet_names else workbook.sheetnames[0]
        workbook.active = workbook.sheetnames.index(default_sheet)

    return output_path


def format_identifier(value: object) -> str:
    if pd.isna(value):
        return ""
    text = normalize_text(value)
    if re.fullmatch(r"\d+\.0+", text):
        return text.split(".", 1)[0]
    return text


def format_display_text(value: object) -> str:
    if pd.isna(value):
        return ""
    return str(value).strip()


def build_cutting_detail_frame(df_department: pd.DataFrame) -> pd.DataFrame:
    if df_department.empty:
        raise ValueError("核算底表里没有裁剪部数据。")

    detail_df = pd.DataFrame(
        {
            "合同号": df_department["工单编号"].map(format_identifier),
            "产品编号": df_department["产品编号"].map(format_identifier),
            "产品名称": df_department["产品名称"].map(format_display_text),
            "工序顺序": df_department["工序顺序"].map(format_identifier),
            "工序编号": df_department["工序编号"].map(format_identifier),
            "工序名称": df_department["工序名称"].map(format_display_text),
            "良品数": df_department["良品数"].map(lambda value: format_quantity(parse_number(value, 0.0))),
            "工资单价": df_department["工资单价"].map(lambda value: round(parse_number(value, 0.0), 6)),
            "生产人员": df_department["生产人员"].map(format_display_text),
        }
    )
    detail_df = detail_df.sort_values(
        ["合同号", "产品编号", "工序顺序", "工序编号", "工序名称", "生产人员"],
        kind="stable",
    ).reset_index(drop=True)
    return detail_df


def apply_cutting_detail_format(ws) -> None:
    title_fill = PatternFill("solid", fgColor="FF1F4E5F")
    header_fill = PatternFill("solid", fgColor="FFD9EAD3")
    total_fill = PatternFill("solid", fgColor="FFFFF2CC")
    title_font = Font(name="Carlito", size=14, bold=True, color="FFFFFFFF")
    header_font = Font(name="Carlito", size=11, bold=True, color="FF1F2933")
    body_font = Font(name="Carlito", size=11, bold=False)
    total_font = Font(name="Carlito", size=11, bold=True)

    ws.merge_cells("A1:J1")
    ws["A1"] = CUTTING_DETAIL_SHEET_NAME
    ws["A1"].fill = title_fill
    ws["A1"].font = title_font
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 18
    ws.row_dimensions[3].height = 16

    for column_letter, width in CUTTING_DETAIL_WIDTHS.items():
        ws.column_dimensions[column_letter].width = width

    max_row = ws.max_row
    max_col = ws.max_column
    for row_index in range(3, max_row + 1):
        for column_index in range(1, max_col + 1):
            cell = ws.cell(row_index, column_index)
            cell.font = body_font
            cell.border = BORDER_THIN
            if column_index == 7:
                cell.number_format = "#,##0"
            elif column_index in {8, 9}:
                cell.number_format = "#,##0.00"

    for column_index in range(1, max_col + 1):
        cell = ws.cell(3, column_index)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    total_row = max_row
    for column_index in range(1, max_col + 1):
        cell = ws.cell(total_row, column_index)
        cell.fill = total_fill
        cell.font = total_font
        cell.alignment = Alignment(vertical="center")
        cell.border = BORDER_THIN
    if total_row >= 4:
        ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=6)


def write_cutting_salary_detail_workbook(
    df_department: pd.DataFrame,
    period_text: str,
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    detail_df = build_cutting_detail_frame(df_department)

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        detail_df[CUTTING_DETAIL_COLUMNS[:8] + CUTTING_DETAIL_COLUMNS[9:]].to_excel(
            writer,
            sheet_name=CUTTING_DETAIL_SHEET_NAME,
            startrow=2,
            index=False,
        )
        workbook = writer.book
        ws = workbook[CUTTING_DETAIL_SHEET_NAME]

        ws.insert_cols(9)
        ws.cell(row=3, column=9, value="工资")
        for row_index in range(4, ws.max_row + 1):
            ws.cell(row=row_index, column=9, value=f"=G{row_index}*H{row_index}")

        total_row = ws.max_row + 1
        ws.cell(row=total_row, column=1, value="总计")
        data_end_row = total_row - 1
        ws.cell(row=total_row, column=7, value=f"=SUM(G4:G{data_end_row})")
        ws.cell(row=total_row, column=9, value=f"=SUM(I4:I{data_end_row})")
        apply_cutting_detail_format(ws)
        workbook.active = workbook.sheetnames.index(CUTTING_DETAIL_SHEET_NAME)

    return output_path


def generate_cutting_salary_detail_file(
    matched_workbook: Path,
    output_dir: Path,
) -> Path:
    matched_path = Path(matched_workbook).expanduser().resolve()
    output_root = Path(output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    base_df = pd.read_excel(matched_path, sheet_name="核算底表")
    if base_df.empty:
        raise ValueError("当前核算底表为空，无法导出裁剪明细底表。")

    try:
        unmatched_df = pd.read_excel(matched_path, sheet_name="生产报表未匹配")
    except Exception:
        unmatched_df = pd.DataFrame()
    if "部门名称" in unmatched_df.columns:
        cutting_unmatched_df = unmatched_df[
            unmatched_df["部门名称"].fillna("").astype(str) == CUTTING_DEPARTMENT_NAME
        ]
        if not cutting_unmatched_df.empty:
            raise ValueError(
                f"裁剪部还有 {len(cutting_unmatched_df)} 行未匹配工序，请先补齐裁剪工价后再导出。"
            )

    base_df["部门名称"] = base_df["部门名称"].fillna("NA").replace("", "NA")
    period_text = build_report_period(base_df)
    df_cutting = base_df[base_df["部门名称"].astype(str) == CUTTING_DEPARTMENT_NAME].copy()
    output_path = output_root / f"裁剪工资底表_明细表_{period_text}.xlsx"
    return write_cutting_salary_detail_workbook(df_cutting, period_text, output_path)


def generate_employee_salary_files(
    matched_workbook: Path,
    output_dir: Path,
) -> list[Path]:
    matched_path = Path(matched_workbook).expanduser().resolve()
    output_root = Path(output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    for old_file in output_root.glob("*.xlsx"):
        old_file.unlink(missing_ok=True)

    base_df = pd.read_excel(matched_path, sheet_name="核算底表")
    if base_df.empty:
        return []

    base_df["部门名称"] = base_df["部门名称"].fillna("NA").replace("", "NA")
    period_text = build_report_period(base_df)

    created_files: list[Path] = []
    for department in sorted(base_df["部门名称"].astype(str).unique()):
        df_department = base_df[base_df["部门名称"].astype(str) == department].copy()
        if df_department.empty:
            continue
        if department == CUTTING_DEPARTMENT_NAME:
            created_files.append(
                write_cutting_salary_detail_workbook(
                    df_department,
                    period_text,
                    output_root / f"裁剪工资底表_明细表_{period_text}.xlsx",
                )
            )
            continue
        created_files.append(
            write_department_workbook(
                department,
                df_department,
                period_text,
                output_root,
            )
        )

    return created_files


def _employee_salary_file_info(workbook_path: Path) -> tuple[str, str]:
    match = re.match(r"(.+?)员工工资表_(.+)\.xlsx$", workbook_path.name)
    if not match:
        return workbook_path.stem, "未知月份"
    return match.group(1), match.group(2)


def _parse_employee_sheet_state(
    department_name: str,
    period_text: str,
    sheet_name: str,
    ws,
) -> dict[str, object]:
    employee_name = re.sub(rf"\s+{re.escape(period_text)}$", "", sheet_name).strip() or sheet_name
    process_rows: list[dict[str, object]] = []
    attendance_qty = 0.0
    attendance_price = 0.0
    time_qty = 0.0
    time_price = set_time_price(department_name, employee_name)
    subsidy_label = "补贴"
    subsidy_qty = 0.0
    subsidy_price = 0.0

    for row in ws.iter_rows(min_row=2, values_only=True):
        product, process, name, quantity, price, _wage = row[:6]
        product_text = normalize_text(product)
        process_text = normalize_text(process)
        name_text = normalize_text(name)
        if str(price).strip() == "总和:":
            continue
        if name_text == "考勤":
            attendance_qty = parse_number(quantity, 0.0)
            attendance_price = parse_number(price, 0.0)
            continue
        if name_text == "计时":
            time_qty = parse_number(quantity, 0.0)
            time_price = parse_number(price, set_time_price(department_name, employee_name))
            continue
        if name_text == "补贴" or (
            not product_text
            and name_text
            and process_text == name_text
            and name_text not in {"考勤", "计时"}
        ):
            subsidy_label = name_text
            subsidy_qty = parse_number(quantity, 0.0)
            subsidy_price = parse_number(price, 0.0)
            continue
        if not any((product_text, process_text, name_text)) and not parse_number(quantity, 0.0) and not parse_number(price, 0.0):
            continue

        process_rows.append(
            {
                "产品名称": product_text,
                "工序顺序": process_text,
                "工序名称": name_text,
                "良品数": format_quantity(parse_number(quantity, 0.0)),
                "工资单价": round(parse_number(price, 0.0), 6),
            }
        )

    return {
        "employee": employee_name,
        "sheet_name": sheet_name,
        "source": "existing",
        "department_name": department_name,
        "period_text": period_text,
        "process_rows": process_rows,
        "attendance_qty": format_quantity(attendance_qty),
        "attendance_price": round(attendance_price, 6),
        "time_qty": format_quantity(time_qty),
        "time_price": round(time_price, 6),
        "subsidy_label": subsidy_label,
        "subsidy_qty": format_quantity(subsidy_qty),
        "subsidy_price": round(subsidy_price, 6),
    }


def build_employee_salary_editor_state(output_dir: Path) -> dict[str, object]:
    output_root = Path(output_dir).expanduser().resolve()
    departments: list[dict[str, object]] = []

    for workbook_path in sorted(output_root.glob("*.xlsx")):
        department_name, period_text = _employee_salary_file_info(workbook_path)
        config = EDITABLE_DEPARTMENT_CONFIG.get(department_name)
        if config is None:
            continue

        workbook = load_workbook(workbook_path, data_only=False)
        employees: list[dict[str, object]] = []
        for sheet_name in workbook.sheetnames:
            ws = workbook[sheet_name]
            employees.append(
                _parse_employee_sheet_state(
                    department_name,
                    period_text,
                    sheet_name,
                    ws,
                )
            )

        departments.append(
            {
                "key": config["key"],
                "label": config["label"],
                "department_name": department_name,
                "period_text": period_text,
                "workbook_name": workbook_path.name,
                "employees": employees,
            }
        )

    return {"departments": departments}


def _coerce_editor_process_rows(rows: object, source: str) -> list[dict[str, object]]:
    if not isinstance(rows, list):
        return []

    normalized_rows: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue

        product_name = str(row.get("产品名称") or "").strip()
        process_order = str(row.get("工序顺序") or "").strip()
        process_name = str(row.get("工序名称") or "").strip()
        if not (
            product_name
            or process_order
            or process_name
            or parse_number(row.get("良品数"), 0.0)
            or parse_number(row.get("工资单价"), 0.0)
        ):
            continue

        normalized_rows.append(
            {
                "产品名称": product_name,
                "工序顺序": process_order if source == "existing" or process_order else process_name,
                "工序名称": process_name if source == "existing" or process_order else "",
                "良品数": format_quantity(parse_number(row.get("良品数"), 0.0)),
                "工资单价": round(parse_number(row.get("工资单价"), 0.0), 6),
            }
        )

    return normalized_rows


def _coerce_editor_employee(employee: dict[str, object], department_name: str, period_text: str) -> dict[str, object]:
    process_rows = employee.get("process_rows")
    supplemental_process_rows = employee.get("supplemental_process_rows")

    legacy_subsidy_amount = parse_number(employee.get("subsidy_amount"), 0.0)
    source = str(employee.get("source") or "manual").strip() or "manual"
    return {
        "employee": str(employee.get("employee") or "").strip(),
        "source": source,
        "department_name": department_name,
        "period_text": period_text,
        "process_rows": _coerce_editor_process_rows(process_rows, source),
        "supplemental_process_rows": _coerce_editor_process_rows(supplemental_process_rows, "manual"),
        "attendance_qty": format_quantity(parse_number(employee.get("attendance_qty"), 0.0)),
        "attendance_price": round(parse_number(employee.get("attendance_price"), 0.0), 6),
        "time_qty": format_quantity(parse_number(employee.get("time_qty"), 0.0)),
        "time_price": round(parse_number(employee.get("time_price"), 0.0), 6),
        "subsidy_label": normalize_text(employee.get("subsidy_label")) or "补贴",
        "subsidy_qty": format_quantity(
            parse_number(
                employee.get("subsidy_qty"),
                1.0 if legacy_subsidy_amount else 0.0,
            )
        ),
        "subsidy_price": round(
            parse_number(
                employee.get("subsidy_price"),
                legacy_subsidy_amount,
            ),
            6,
        ),
    }


def write_department_workbook_from_editor_state(
    department_name: str,
    period_text: str,
    employees: list[dict[str, object]],
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    employee_sheet_names: list[str] = []

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        for employee in employees:
            normalized_employee = _coerce_editor_employee(employee, department_name, period_text)
            employee_name = normalized_employee["employee"]
            if not employee_name:
                continue

            sheet_df, _piece_total = build_employee_sheet_frame(
                employee=employee_name,
                department=department_name,
                process_rows=(
                    list(normalized_employee["process_rows"])
                    + list(normalized_employee["supplemental_process_rows"])
                ),
                attendance_qty=normalized_employee["attendance_qty"],
                attendance_price=normalized_employee["attendance_price"],
                time_qty=normalized_employee["time_qty"],
                time_price=normalized_employee["time_price"],
                subsidy_qty=normalized_employee["subsidy_qty"],
                subsidy_price=normalized_employee["subsidy_price"],
                subsidy_label=normalized_employee["subsidy_label"],
            )
            sheet_name = safe_sheet_name(f"{employee_name} {period_text}")
            sheet_df.to_excel(writer, sheet_name=sheet_name, index=False)
            employee_sheet_names.append(sheet_name)

        if not employee_sheet_names:
            pd.DataFrame([{"提示": "当前部门没有可生成的员工工资数据。"}]).to_excel(
                writer,
                sheet_name="说明",
                index=False,
            )

        workbook = writer.book
        for sheet_name in workbook.sheetnames:
            apply_sheet_format(workbook[sheet_name])

        default_sheet = employee_sheet_names[0] if employee_sheet_names else workbook.sheetnames[0]
        workbook.active = workbook.sheetnames.index(default_sheet)

    return output_path


def save_employee_salary_editor_department(
    editor_state: dict[str, object],
    *,
    department_key: str,
    employees: list[dict[str, object]],
    output_dir: Path,
) -> tuple[dict[str, object], Path]:
    departments = list(editor_state.get("departments") or [])
    updated_departments: list[dict[str, object]] = []
    target_output_path: Path | None = None

    for department in departments:
        current_key = str(department.get("key") or "")
        if current_key != department_key:
            updated_departments.append(department)
            continue

        department_name = str(department.get("department_name") or "")
        period_text = str(department.get("period_text") or "未知月份")
        workbook_name = str(department.get("workbook_name") or f"{department_name}员工工资表_{period_text}.xlsx")
        existing_employee_map = {
            str(item.get("employee") or ""): item
            for item in list(department.get("employees") or [])
        }

        normalized_employees = []
        for item in employees:
            employee_name = str(item.get("employee") or "").strip()
            if not employee_name:
                continue

            normalized_employee = _coerce_editor_employee(item, department_name, period_text)
            if (
                normalized_employee["source"] == "existing"
                and not normalized_employee["process_rows"]
                and employee_name in existing_employee_map
            ):
                normalized_employee["process_rows"] = list(
                    existing_employee_map[employee_name].get("process_rows") or []
                )
            normalized_employees.append(normalized_employee)

        updated_department = {
            **department,
            "employees": normalized_employees,
        }
        updated_departments.append(updated_department)
        target_output_path = Path(output_dir).expanduser().resolve() / workbook_name
        write_department_workbook_from_editor_state(
            department_name,
            period_text,
            normalized_employees,
            target_output_path,
        )

    if target_output_path is None:
        raise ValueError("当前部门不存在，无法保存网页编辑内容。")

    return {"departments": updated_departments}, target_output_path


def run_salary_reconcile(
    process_file: Path,
    performance_file: Path,
    report_file: Path,
    temporary_price_overrides: dict[str, object] | None = None,
) -> dict[str, pd.DataFrame]:
    process_path = Path(process_file).expanduser().resolve()
    performance_path = Path(performance_file).expanduser().resolve()
    report_path = Path(report_file).expanduser().resolve()

    (
        process_summary_df,
        process_result_df,
        process_unmatched_df,
        duplicate_df,
        _performance_resolved_df,
    ) = build_process_match_result(process_path, performance_path)

    mapping_df = build_mapping_lookup(process_result_df)
    report_df = load_report_df(report_path)
    detail_df = build_report_detail_df(report_df, mapping_df)
    detail_df = apply_temporary_price_overrides(detail_df, temporary_price_overrides)
    accounting_df = build_accounting_base_df(detail_df)
    report_summary_df = build_report_summary_df(detail_df, accounting_df)
    unmatched_override_df = build_unmatched_override_rows(
        detail_df,
        temporary_price_overrides,
    )
    report_unmatched_df = detail_df[detail_df["匹配状态"] == "未匹配"].copy()

    return {
        "process_summary_df": process_summary_df,
        "process_result_df": process_result_df,
        "process_unmatched_df": process_unmatched_df,
        "duplicate_df": duplicate_df,
        "report_summary_df": report_summary_df,
        "detail_df": detail_df,
        "accounting_df": accounting_df,
        "report_unmatched_df": report_unmatched_df,
        "unmatched_override_df": unmatched_override_df,
    }


def merge_process_and_performance(
    process_file: Path,
    performance_file: Path,
    report_file: Path,
    output_dir: Path,
) -> list[Path]:
    process_path = Path(process_file).expanduser().resolve()
    performance_path = Path(performance_file).expanduser().resolve()
    report_path = Path(report_file).expanduser().resolve()
    output_root = Path(output_dir).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    result = run_salary_reconcile(process_path, performance_path, report_path)
    process_summary_df = result["process_summary_df"]
    process_result_df = result["process_result_df"]
    process_unmatched_df = result["process_unmatched_df"]
    duplicate_df = result["duplicate_df"]
    report_summary_df = result["report_summary_df"]
    detail_df = result["detail_df"]
    accounting_df = result["accounting_df"]

    output_workbook = output_root / "工资核算第一步_三方核对结果.xlsx"
    outputs: list[Path] = [
        write_combined_output(
            output_workbook,
            process_summary_df,
            process_result_df,
            process_unmatched_df,
            duplicate_df,
            report_summary_df,
            detail_df,
            accounting_df,
        )
    ]

    report_unmatched_df = detail_df[detail_df["匹配状态"] == "未匹配"].copy()
    if not report_unmatched_df.empty:
        notice_path = output_root / "生产报表未匹配提醒.txt"
        notice_path.write_text(build_unmatched_notice(report_unmatched_df), encoding="utf-8")
        outputs.append(notice_path)
        print(f"提醒：生产报表有 {len(report_unmatched_df)} 行未匹配，请优先查看“生产报表未匹配提醒.txt”。")
    else:
        print("生产报表已全部匹配成功。")

    print(f"生产报表匹配成功：{(detail_df['匹配状态'] == '已匹配').sum()}/{len(detail_df)}")
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description="工资核算第一步：工序、绩效、生产报表三方核对。")
    parser.add_argument("process_file", type=Path, help="工序文件")
    parser.add_argument("performance_file", type=Path, help="绩效工资配置文件")
    parser.add_argument("report_file", type=Path, help="生产报表文件")
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("outputs"),
        help="输出目录",
    )
    args = parser.parse_args()

    outputs = merge_process_and_performance(
        args.process_file,
        args.performance_file,
        args.report_file,
        args.output_dir,
    )
    for path in outputs:
        print(f"已生成: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
