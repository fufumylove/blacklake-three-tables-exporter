#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Kmart 订单核对小程序（按 PO号 + 产品号）— 适配你提供的两份“原文件”格式

匹配键（Key）：
- PO 报表：PO No. + Keycode/ Style No.
- 采购计划：客户合同 + 产品编号（自动取括号前）

核对规则：
- 仅核对 KMART（但排除 Kmart Global）
- ExpectedDelivery = FF Due Date - 7 天
- ExpectedDelivery 应等于 采购计划的 交货日期（只比日期，不比时间）
- 数量对比：PO 报表 Total Qty vs 采购计划 合同数量
- Cancel 规则：
  1) 若 PO 报表 Order Status 为 Cancel/Cancelled，则 Total Qty 视为 0 再对比
  2) 若 Cancel 的订单在采购计划里匹配不到（PO号+产品号对不上），则直接忽略，不进入任何结果

输出（Excel，4个sheet）：
- Summary
- PO_Level
- Item_Level_Detail
- Mismatches

运行方式：
- 直接运行脚本，会弹窗选择两个文件并输出结果
"""

import os
import re
import traceback
import pandas as pd

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox
    TK_AVAILABLE = True
except ImportError:
    tk = None
    filedialog = None
    messagebox = None
    TK_AVAILABLE = False

SUPPORTED_EXTS = (".xlsx", ".xls")


# ---------------- 工具函数 ----------------
def to_date_only(series):
    """转为日期（忽略时间），无法解析则 NaT"""
    return pd.to_datetime(series, errors="coerce").dt.floor("D")


def norm_code(x):
    """把编码统一成字符串，去掉 .0，去掉两端空格"""
    if pd.isna(x):
        return None
    s = str(x).strip()
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    return s


def clean_product_no_from_plan(x):
    """采购计划 产品编号：42569886（xxxx） -> 42569886"""
    s = norm_code(x)
    if not s:
        return None
    s = re.split(r"[（(]", s)[0].strip()
    return s if s else None


def is_cancel_status(x) -> bool:
    """Order Status 是否为取消：兼容 'XO - Cancelled' / 'Cancelled' / 'Cancel' 等"""
    if pd.isna(x):
        return False
    s = str(x).strip().lower()
    return "cancel" in s  # 包含 cancel / cancelled


def keep_kmart_exclude_global(series: pd.Series) -> pd.Series:
    """
    保留包含 'KMART' 的行，但排除包含 'KMART GLOBAL'（不区分大小写）。
    适用于 Customer Name / 客户简称。
    """
    s = series.astype(str)
    is_kmart = s.str.contains("KMART", case=False, na=False)
    is_global = s.str.contains(r"KMART\s*GLOBAL", case=False, na=False)
    return is_kmart & (~is_global)


# ---------------- 读取文件 ----------------
def read_po_report(po_file: str) -> pd.DataFrame:
    """
    Vendor Purchase Orders - Quantity by Items...
    Sheet1: 第3行是表头（header=2）
    """
    df = pd.read_excel(po_file, sheet_name="Sheet1", header=2)
    df = df.dropna(axis=1, how="all")

    needed = ["PO No.", "Customer Name", "Keycode/ Style No.", "FF Due Date", "Total Qty", "Order Status"]
    missing = [c for c in needed if c not in df.columns]
    if missing:
        raise ValueError(
            "第一个文件（PO报表）缺少关键列：\n- " + "\n- ".join(missing) +
            "\n\n实际列名如下：\n" + ", ".join(map(str, df.columns))
        )

    # 只看 KMART（排除 Kmart Global）
    df = df[keep_kmart_exclude_global(df["Customer Name"])].copy()

    # 规范化 Key 字段
    df["PO_No"] = df["PO No."].apply(norm_code)
    df["Product_No"] = df["Keycode/ Style No."].apply(norm_code)

    # 日期
    df["FF_Due_Date"] = to_date_only(df["FF Due Date"])
    df["Expected_Delivery"] = df["FF_Due_Date"] - pd.Timedelta(days=7)

    # Cancel 标记
    df["Is_Cancelled"] = df["Order Status"].apply(is_cancel_status)

    # 数量：取消的视为0
    qty = pd.to_numeric(df["Total Qty"], errors="coerce")
    qty = qty.where(~df["Is_Cancelled"], 0)
    df["PO_Qty"] = qty

    # 保留原顺序：加一个行号用于后续排序
    df["_po_row_order"] = range(1, len(df) + 1)

    # 丢掉无效 key
    df = df[df["PO_No"].notna() & df["Product_No"].notna()].copy()
    return df


def read_plan(plan_file: str) -> pd.DataFrame:
    """
    采购计划.xlsx
    Sheet: 表头在第1行（header=0）
    """
    df = pd.read_excel(plan_file, sheet_name=0, header=0)
    df = df.dropna(axis=1, how="all")

    needed = ["客户简称", "客户合同", "产品编号", "交货日期", "合同数量"]
    missing = [c for c in needed if c not in df.columns]
    if missing:
        raise ValueError(
            "第二个文件（采购计划）缺少关键列：\n- " + "\n- ".join(missing) +
            "\n\n实际列名如下：\n" + ", ".join(map(str, df.columns))
        )

    # 只看 KMART（排除 Kmart Global）
    df = df[keep_kmart_exclude_global(df["客户简称"])].copy()

    df["PO_No"] = df["客户合同"].apply(norm_code)
    df["Product_No"] = df["产品编号"].apply(clean_product_no_from_plan)

    df["Delivery_Date"] = to_date_only(df["交货日期"])
    df["Plan_Qty"] = pd.to_numeric(df["合同数量"], errors="coerce")

    df = df[df["PO_No"].notna() & df["Product_No"].notna()].copy()
    return df


# ---------------- 核对逻辑 ----------------
def reconcile(po_file: str, plan_file: str, out_path: str):
    df_po = read_po_report(po_file)
    df_pl = read_plan(plan_file)

    # 按 PO号 + 产品号 合并（left join 保留 PO 原顺序）
    merged = df_po.merge(
        df_pl[["PO_No", "Product_No", "Delivery_Date", "Plan_Qty"]],
        on=["PO_No", "Product_No"],
        how="left",
        indicator=True
    )

    # ✅ 新规则：Cancel 且匹配不到采购计划 -> 直接忽略（不进任何结果）
    ignore_cancel_unmatched = merged["Is_Cancelled"].fillna(False) & merged["_merge"].eq("left_only")
    merged = merged[~ignore_cancel_unmatched].copy()

    # 采购计划有但 PO 没有
    only_plan = df_pl.merge(
        df_po[["PO_No", "Product_No"]].drop_duplicates(),
        on=["PO_No", "Product_No"],
        how="left",
        indicator=True
    )
    only_plan = only_plan[only_plan["_merge"] == "left_only"].copy()

    # 日期差（天）
    merged["Date_Delta_Days"] = (merged["Delivery_Date"] - merged["Expected_Delivery"]).dt.days
    merged["Date_Match"] = merged["Date_Delta_Days"].fillna(999999).eq(0)

    # 数量差
    merged["Qty_Delta"] = merged["Plan_Qty"] - merged["PO_Qty"]
    merged["Qty_Match"] = merged["Qty_Delta"].fillna(999999).eq(0)

    merged["Missing_In_Plan"] = merged["_merge"].eq("left_only") | merged["Delivery_Date"].isna()

    def classify(r):
        if bool(r["Missing_In_Plan"]):
            return "PO有但采购计划缺失"
        date_ok = bool(r["Date_Match"])
        qty_ok = bool(r["Qty_Match"])
        if date_ok and qty_ok:
            return "日期&数量一致"
        if (not date_ok) and qty_ok:
            return "日期不一致"
        if date_ok and (not qty_ok):
            return "数量不一致"
        return "日期&数量都不一致"

    merged["Status"] = merged.apply(classify, axis=1)

    # 明细（按 PO 原顺序）
    item_detail = merged[[
        "PO_No", "Product_No",
        "FF_Due_Date", "Expected_Delivery",
        "Delivery_Date", "Date_Delta_Days",
        "PO_Qty", "Plan_Qty", "Qty_Delta",
        "Status",
        "Order Status",
        "Is_Cancelled",
        "_po_row_order"
    ]].copy().sort_values(["_po_row_order"], kind="stable").drop(columns=["_po_row_order"])

    # 异常清单
    mismatches = item_detail[item_detail["Status"] != "日期&数量一致"].copy()

    # 追加：采购计划有但 PO 缺失
    if len(only_plan) > 0:
        only_plan_out = pd.DataFrame({
            "PO_No": only_plan["PO_No"],
            "Product_No": only_plan["Product_No"],
            "FF_Due_Date": pd.NaT,
            "Expected_Delivery": pd.NaT,
            "Delivery_Date": only_plan["Delivery_Date"],
            "Date_Delta_Days": pd.NA,
            "PO_Qty": pd.NA,
            "Plan_Qty": only_plan["Plan_Qty"],
            "Qty_Delta": pd.NA,
            "Status": "采购计划有但PO报表缺失",
            "Order Status": pd.NA,
            "Is_Cancelled": False
        })
        mismatches = pd.concat([mismatches, only_plan_out], ignore_index=True)

    # PO 级汇总
    def status_breakdown(s):
        vc = s.value_counts(dropna=False)
        return " ; ".join([f"{k}:{int(v)}" for k, v in vc.items()])

    po_level = item_detail.groupby("PO_No", dropna=False).apply(
        lambda g: pd.Series({
            "Lines": len(g),
            "PO_Qty_Sum": pd.to_numeric(g["PO_Qty"], errors="coerce").sum(skipna=True),
            "Plan_Qty_Sum": pd.to_numeric(g["Plan_Qty"], errors="coerce").sum(skipna=True),
            "Date_Mismatch_Lines": int((g["Date_Delta_Days"].fillna(999999) != 0).sum()),
            "Missing_In_Plan_Lines": int(g["Delivery_Date"].isna().sum()),
            "Qty_Mismatch_Lines": int((g["Qty_Delta"].fillna(999999) != 0).sum()),
            "Status_Breakdown": status_breakdown(g["Status"]),
        })
    ).reset_index()

    # Summary（含 only_plan；注意 merged 已剔除“cancel且计划缺失”的行）
    summary_series = pd.concat([
        merged["Status"],
        pd.Series(["采购计划有但PO报表缺失"] * len(only_plan))
    ], ignore_index=True)

    summary = summary_series.value_counts().reset_index()
    summary.columns = ["Category", "Count"]
    summary["Percent"] = (summary["Count"] / summary["Count"].sum()).round(6)

    # 写 Excel
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        summary.to_excel(writer, sheet_name="Summary", index=False)
        po_level.to_excel(writer, sheet_name="PO_Level", index=False)
        item_detail.to_excel(writer, sheet_name="Item_Level_Detail", index=False)
        mismatches.to_excel(writer, sheet_name="Mismatches", index=False)

        # 冻结+筛选
        for sn in ["Summary", "PO_Level", "Item_Level_Detail", "Mismatches"]:
            ws = writer.book[sn]
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions


# ---------------- GUI ----------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("Kmart 核对工具（排除 Global；Cancel缺失忽略）")
        root.geometry("900x320")

        self.po_path = tk.StringVar()
        self.plan_path = tk.StringVar()
        self.out_dir = tk.StringVar(value=os.path.join(os.path.expanduser("~"), "Desktop"))
        self.out_name = tk.StringVar(value="Kmart_核对结果_PO+产品号.xlsx")

        frm = tk.Frame(root, padx=14, pady=14)
        frm.pack(fill="both", expand=True)
        frm.grid_columnconfigure(1, weight=1)

        tk.Label(frm, text="第一个文件（PO 报表）:").grid(row=0, column=0, sticky="w")
        tk.Entry(frm, textvariable=self.po_path, width=80).grid(row=0, column=1, sticky="we")
        tk.Button(frm, text="选择…", command=self.pick_po).grid(row=0, column=2, padx=8)

        tk.Label(frm, text="第二个文件（采购计划）:").grid(row=1, column=0, sticky="w", pady=8)
        tk.Entry(frm, textvariable=self.plan_path, width=80).grid(row=1, column=1, sticky="we")
        tk.Button(frm, text="选择…", command=self.pick_plan).grid(row=1, column=2, padx=8)

        tk.Label(frm, text="输出文件夹:").grid(row=2, column=0, sticky="w")
        tk.Entry(frm, textvariable=self.out_dir, width=80).grid(row=2, column=1, sticky="we")
        tk.Button(frm, text="选择…", command=self.pick_out_dir).grid(row=2, column=2, padx=8)

        tk.Label(frm, text="输出文件名:").grid(row=3, column=0, sticky="w", pady=8)
        tk.Entry(frm, textvariable=self.out_name, width=45).grid(row=3, column=1, sticky="w")

        tk.Button(frm, text="开始核对并生成结果", height=2, command=self.run).grid(row=4, column=1, sticky="w", pady=18)

        tip = (
            "筛选：包含 KMART 但排除 KMART GLOBAL\n"
            "Key：PO No. + Keycode/ Style No.  ↔  客户合同 + 产品编号(括号前)\n"
            "日期：FF Due Date - 7 天  ↔  交货日期\n"
            "数量：Total Qty（Cancel=0）↔ 合同数量；Cancel 且计划缺失的行会被忽略"
        )
        tk.Label(frm, text=tip, fg="#333").grid(row=5, column=0, columnspan=3, sticky="w")

    def pick_po(self):
        p = filedialog.askopenfilename(title="选择第一个文件（PO报表）", filetypes=[("Excel", "*.xlsx *.xls")])
        if p:
            self.po_path.set(p)

    def pick_plan(self):
        p = filedialog.askopenfilename(title="选择第二个文件（采购计划）", filetypes=[("Excel", "*.xlsx *.xls")])
        if p:
            self.plan_path.set(p)

    def pick_out_dir(self):
        p = filedialog.askdirectory(title="选择输出文件夹")
        if p:
            self.out_dir.set(p)

    def run(self):
        po = self.po_path.get().strip()
        pl = self.plan_path.get().strip()
        out_dir = self.out_dir.get().strip()
        out_name = self.out_name.get().strip()

        if not po or not os.path.exists(po) or not po.lower().endswith(SUPPORTED_EXTS):
            messagebox.showerror("错误", "请选择有效的第一个 Excel 文件（PO报表）。")
            return
        if not pl or not os.path.exists(pl) or not pl.lower().endswith(SUPPORTED_EXTS):
            messagebox.showerror("错误", "请选择有效的第二个 Excel 文件（采购计划）。")
            return
        if not out_dir or not os.path.isdir(out_dir):
            messagebox.showerror("错误", "请选择有效的输出文件夹。")
            return
        if not out_name.lower().endswith(".xlsx"):
            out_name += ".xlsx"

        out_path = os.path.join(out_dir, out_name)

        try:
            reconcile(po, pl, out_path)
            messagebox.showinfo("完成", f"已生成：\n{out_path}")
        except Exception as e:
            tb = traceback.format_exc()
            messagebox.showerror("运行失败", f"{e}\n\n--- Debug ---\n{tb}")


def main():
    if not TK_AVAILABLE or tk is None:
        raise SystemExit("当前环境没有 tkinter，请通过网页工具运行，或在本地安装 tkinter 后使用桌面界面。")
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
