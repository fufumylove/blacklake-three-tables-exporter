#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
TARGET 订单核对小程序（按 PO号 + 产品号）— 对比：
1) Lynx PO Extract（支持 .csv / .xlsx）
   - 关键列：PO_NO, KMART_KEYCODE, FF_DATE, ORDER_QTY
   - 可选列：PO_STATUS, PO_LINE_STATUS, APN, PRD_LVL_NUMBER, PRD_DESC
   - FF_DATE 通常是 dd/mm/yyyy，需要按 dayfirst=True 解析
2) 采购合同/采购计划（Excel）
   - 关键列：客户合同, 产品编号, 交货日期, 合同数量
   - 可选列：客户简称、产品条码

匹配键：
- Lynx：PO_NO + KMART_KEYCODE
- 合同：客户合同 + 产品编号（取括号前）

日期规则：
- ExpectedDelivery = FF_DATE - 7 天
- ExpectedDelivery 应等于 合同的 交货日期（只比日期，不比时间）

数量规则：
- Lynx 可能同一个 PO+产品号拆多行：先按 (PO_NO, KMART_KEYCODE) 汇总 ORDER_QTY 求和
- 合同数量：使用“合同数量”

取消规则（可选，默认开启）：
- 若 Lynx 行 PO_STATUS 或 PO_LINE_STATUS 含 cancel/cancelled，则该行 ORDER_QTY 视为 0 再汇总

输出 Excel（4个sheet）：
- Summary
- PO_Level
- Item_Level_Detail
- Mismatches

运行方式：
- 直接运行脚本，会弹窗选择两个文件并输出结果
"""

import os
import re
import csv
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

SUPPORTED_EXTS = (".xlsx", ".xls", ".csv")


# ---------------- 工具函数 ----------------
def to_date_only(series, *, dayfirst=False):
    """转为日期（忽略时间），无法解析则 NaT"""
    return pd.to_datetime(series, errors="coerce", dayfirst=dayfirst).dt.floor("D")


def norm_code(x):
    """把编码统一成字符串，去掉 .0，去掉两端空格"""
    if pd.isna(x):
        return None
    s = str(x).strip()
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    return s if s else None


def clean_product_no_from_contract(x):
    """合同/采购计划 产品编号：43710591（72433492*24A） -> 43710591"""
    s = norm_code(x)
    if not s:
        return None
    s = re.split(r"[（(]", s)[0].strip()
    return s if s else None


def status_breakdown(series: pd.Series) -> str:
    vc = series.value_counts(dropna=False)
    return " ; ".join([f"{k}:{int(v)}" for k, v in vc.items()])


def uniq_join(s: pd.Series, limit=8) -> str:
    vals = [str(x) for x in s.dropna().astype(str) if str(x).strip() != ""]
    if not vals:
        return ""
    uniq = list(dict.fromkeys(vals))
    return " | ".join(uniq[:limit])


# ---------------- CSV 鲁棒读取（关键修复） ----------------
def read_csv_robust(path: str, encoding: str = "utf-8-sig") -> pd.DataFrame:
    """
    兼容：数据列数 > 表头列数 的 CSV（避免 pandas 自动 MultiIndex / 列错位）
    做法：用 csv.reader 探测最大列数，若更长则给缺失表头补 EXTRA_*
    """
    with open(path, "r", encoding=encoding, newline="") as f:
        r = csv.reader(f)
        header = next(r)
        max_cols = len(header)
        for _ in range(200):  # 探测前 200 行，足够识别列数异常
            try:
                row = next(r)
            except StopIteration:
                break
            max_cols = max(max_cols, len(row))

    if max_cols > len(header):
        extra = [f"EXTRA_{i}" for i in range(1, max_cols - len(header) + 1)]
        names = header + extra
        # index_col=False：强制不让 pandas 把前几列当 index
        return pd.read_csv(path, encoding=encoding, names=names, header=0, index_col=False)

    return pd.read_csv(path, encoding=encoding, index_col=False)


# ---------------- 读取 Lynx（csv / xlsx） ----------------
def _read_lynx_df(df: pd.DataFrame, *, apply_cancel_rule: bool = True) -> pd.DataFrame:
    df = df.dropna(axis=1, how="all").copy()

    needed = ["PO_NO", "KMART_KEYCODE", "FF_DATE", "ORDER_QTY"]
    missing = [c for c in needed if c not in df.columns]
    if missing:
        raise ValueError(
            "第一个文件（Lynx PO Extract）缺少关键列：\n- " + "\n- ".join(missing) +
            "\n\n实际列名如下：\n" + ", ".join(map(str, df.columns))
        )

    df["PO_No"] = df["PO_NO"].apply(norm_code)
    df["Product_No"] = df["KMART_KEYCODE"].apply(norm_code)

    df["FF_Date"] = to_date_only(df["FF_DATE"], dayfirst=True)
    df["Expected_Delivery"] = df["FF_Date"] - pd.Timedelta(days=7)

    qty = pd.to_numeric(df["ORDER_QTY"], errors="coerce")

    # --- 关键修复：取消行标记用“向量化 bool mask”，保证永远是 bool，避免 ~float 报错 ---
    if apply_cancel_rule:
        po_status = df["PO_STATUS"] if "PO_STATUS" in df.columns else pd.Series([""] * len(df), index=df.index)
        line_status = df["PO_LINE_STATUS"] if "PO_LINE_STATUS" in df.columns else pd.Series([""] * len(df), index=df.index)

        cancel_mask = (
            po_status.astype(str).str.contains("cancel", case=False, na=False) |
            line_status.astype(str).str.contains("cancel", case=False, na=False)
        )

        df["Is_Cancelled"] = cancel_mask.astype(bool)
        qty = qty.where(~df["Is_Cancelled"], 0)
    else:
        df["Is_Cancelled"] = False

    df["Lynx_Qty_Row"] = qty
    df = df[df["PO_No"].notna() & df["Product_No"].notna()].copy()

    agg_dict = {
        "Lynx_Qty": ("Lynx_Qty_Row", "sum"),
        "FF_Date_Min": ("FF_Date", "min"),
        "FF_Date_Max": ("FF_Date", "max"),
        "Expected_Delivery_Min": ("Expected_Delivery", "min"),
        "Expected_Delivery_Max": ("Expected_Delivery", "max"),
        "Cancelled_Lines": ("Is_Cancelled", "sum"),
        "Lines_In_Lynx": ("PO_No", "size"),
    }
    if "APN" in df.columns:
        agg_dict["Lynx_APN"] = ("APN", lambda s: uniq_join(s, limit=10))
    if "PRD_LVL_NUMBER" in df.columns:
        agg_dict["Lynx_PRD_LVL_NUMBER"] = ("PRD_LVL_NUMBER", lambda s: uniq_join(s, limit=10))
    if "PRD_DESC" in df.columns:
        agg_dict["Lynx_PRD_DESC"] = ("PRD_DESC", lambda s: uniq_join(s, limit=6))

    lynx_agg = (
        df.groupby(["PO_No", "Product_No"], dropna=False)
          .agg(**agg_dict)
          .reset_index()
    )
    lynx_agg["FF_Date_Range_Days"] = (lynx_agg["FF_Date_Max"] - lynx_agg["FF_Date_Min"]).dt.days
    lynx_agg["Expected_Delivery_Range_Days"] = (lynx_agg["Expected_Delivery_Max"] - lynx_agg["Expected_Delivery_Min"]).dt.days
    return lynx_agg


def read_lynx_po_extract(po_file: str, *, apply_cancel_rule: bool = True) -> pd.DataFrame:
    ext = os.path.splitext(po_file)[1].lower()
    if ext == ".csv":
        try:
            df = read_csv_robust(po_file, encoding="utf-8-sig")
        except UnicodeDecodeError:
            df = read_csv_robust(po_file, encoding="utf-8")
        return _read_lynx_df(df, apply_cancel_rule=apply_cancel_rule)

    df = pd.read_excel(po_file, sheet_name=0, header=0)
    return _read_lynx_df(df, apply_cancel_rule=apply_cancel_rule)


# ---------------- 读取 采购合同/采购计划 ----------------
def read_purchase_contract(contract_file: str) -> pd.DataFrame:
    df = pd.read_excel(contract_file, sheet_name=0, header=0)
    df = df.dropna(axis=1, how="all")

    needed = ["客户合同", "产品编号", "交货日期", "合同数量"]
    missing = [c for c in needed if c not in df.columns]
    if missing:
        raise ValueError(
            "第二个文件（采购合同/采购计划）缺少关键列：\n- " + "\n- ".join(missing) +
            "\n\n实际列名如下：\n" + ", ".join(map(str, df.columns))
        )

    # 如果有“客户简称”，且确实有 TARGET，就筛选 TARGET
    if "客户简称" in df.columns:
        mask = df["客户简称"].astype(str).str.contains("TARGET", case=False, na=False)
        if mask.any():
            df = df[mask].copy()

    df["PO_No"] = df["客户合同"].apply(norm_code)
    df["Product_No"] = df["产品编号"].apply(clean_product_no_from_contract)

    df["Delivery_Date"] = to_date_only(df["交货日期"], dayfirst=False)
    df["Contract_Qty_Row"] = pd.to_numeric(df["合同数量"], errors="coerce")

    if "客户简称" in df.columns:
        df["Customer_Short"] = df["客户简称"].astype(str)
    if "产品条码" in df.columns:
        df["Barcode"] = df["产品条码"].astype(str)

    df = df[df["PO_No"].notna() & df["Product_No"].notna()].copy()

    agg_dict = {
        "Contract_Qty": ("Contract_Qty_Row", "sum"),
        "Delivery_Date_Min": ("Delivery_Date", "min"),
        "Delivery_Date_Max": ("Delivery_Date", "max"),
        "Lines_In_Contract": ("PO_No", "size"),
    }
    if "Customer_Short" in df.columns:
        agg_dict["Customer_Short"] = ("Customer_Short", lambda s: (s.dropna().astype(str).iloc[0] if len(s.dropna()) else ""))
    if "Barcode" in df.columns:
        agg_dict["Barcode"] = ("Barcode", lambda s: uniq_join(s, limit=10))

    contract_agg = (
        df.groupby(["PO_No", "Product_No"], dropna=False)
          .agg(**agg_dict)
          .reset_index()
    )
    contract_agg["Delivery_Date_Range_Days"] = (contract_agg["Delivery_Date_Max"] - contract_agg["Delivery_Date_Min"]).dt.days
    return contract_agg


# ---------------- 核对逻辑 ----------------
def reconcile(lynx_file: str, contract_file: str, out_path: str, *, apply_cancel_rule: bool = True):
    lynx = read_lynx_po_extract(lynx_file, apply_cancel_rule=apply_cancel_rule)
    contract = read_purchase_contract(contract_file)

    # 合同为主：合同每一行在 Lynx 是否存在
    merged = contract.merge(
        lynx,
        on=["PO_No", "Product_No"],
        how="left",
        indicator=True
    )

    # Lynx 有但合同没有
    only_lynx = lynx.merge(
        contract[["PO_No", "Product_No"]].drop_duplicates(),
        on=["PO_No", "Product_No"],
        how="left",
        indicator=True
    )
    only_lynx = only_lynx[only_lynx["_merge"] == "left_only"].copy()

    merged["Expected_Delivery"] = merged["Expected_Delivery_Min"]
    merged["FF_Date"] = merged["FF_Date_Min"]
    merged["Delivery_Date"] = merged["Delivery_Date_Min"]

    merged["Date_Delta_Days"] = (merged["Delivery_Date"] - merged["Expected_Delivery"]).dt.days
    merged["Date_Match"] = merged["Date_Delta_Days"].fillna(999999).eq(0)

    merged["Qty_Delta"] = merged["Contract_Qty"] - merged["Lynx_Qty"]
    merged["Qty_Match"] = merged["Qty_Delta"].fillna(999999).eq(0)

    merged["Missing_In_Lynx"] = merged["_merge"].eq("left_only") | merged["Lynx_Qty"].isna()

    def classify(r):
        if bool(r["Missing_In_Lynx"]):
            return "采购合同有但Lynx缺失"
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

    cols = [
        "PO_No", "Product_No",
        "Delivery_Date", "Expected_Delivery", "FF_Date", "Date_Delta_Days",
        "Contract_Qty", "Lynx_Qty", "Qty_Delta",
        "Status",
        "Lines_In_Contract", "Lines_In_Lynx",
        "Cancelled_Lines",
        "Delivery_Date_Range_Days", "FF_Date_Range_Days", "Expected_Delivery_Range_Days",
    ]
    if "Customer_Short" in merged.columns:
        cols.insert(2, "Customer_Short")
    if "Barcode" in merged.columns:
        cols.append("Barcode")
    for optional in ["Lynx_APN", "Lynx_PRD_LVL_NUMBER", "Lynx_PRD_DESC"]:
        if optional in merged.columns:
            cols.append(optional)

    item_detail = merged[cols].copy().sort_values(["PO_No", "Product_No"], kind="stable")
    mismatches = item_detail[item_detail["Status"] != "日期&数量一致"].copy()

    if len(only_lynx) > 0:
        only_lynx_out = pd.DataFrame({
            "PO_No": only_lynx["PO_No"],
            "Product_No": only_lynx["Product_No"],
            "Delivery_Date": pd.NaT,
            "Expected_Delivery": only_lynx["Expected_Delivery_Min"],
            "FF_Date": only_lynx["FF_Date_Min"],
            "Date_Delta_Days": pd.NA,
            "Contract_Qty": pd.NA,
            "Lynx_Qty": only_lynx["Lynx_Qty"],
            "Qty_Delta": pd.NA,
            "Status": "Lynx有但采购合同缺失",
            "Lines_In_Contract": 0,
            "Lines_In_Lynx": only_lynx["Lines_In_Lynx"],
            "Cancelled_Lines": only_lynx["Cancelled_Lines"],
            "Delivery_Date_Range_Days": pd.NA,
            "FF_Date_Range_Days": only_lynx["FF_Date_Range_Days"],
            "Expected_Delivery_Range_Days": only_lynx["Expected_Delivery_Range_Days"],
        })
        if "Customer_Short" in item_detail.columns:
            only_lynx_out["Customer_Short"] = ""
        if "Barcode" in item_detail.columns:
            only_lynx_out["Barcode"] = ""
        for optional in ["Lynx_APN", "Lynx_PRD_LVL_NUMBER", "Lynx_PRD_DESC"]:
            if optional in only_lynx.columns:
                only_lynx_out[optional] = only_lynx.get(optional, "")
        mismatches = pd.concat([mismatches, only_lynx_out[item_detail.columns]], ignore_index=True)

    # ---- PO_Level：改为 groupby.agg，避免 apply 弃用警告 ----
    g = item_detail.groupby("PO_No", dropna=False)
    po_level = g.agg(
        Lines=("Product_No", "size"),
        Contract_Qty_Sum=("Contract_Qty", lambda s: pd.to_numeric(s, errors="coerce").sum(skipna=True)),
        Lynx_Qty_Sum=("Lynx_Qty", lambda s: pd.to_numeric(s, errors="coerce").sum(skipna=True)),
        Date_Mismatch_Lines=("Date_Delta_Days", lambda s: int((s.fillna(999999) != 0).sum())),
        Qty_Mismatch_Lines=("Qty_Delta", lambda s: int((s.fillna(999999) != 0).sum())),
        Missing_In_Lynx_Lines=("Status", lambda s: int((s == "采购合同有但Lynx缺失").sum())),
        Cancelled_Lines_Total=("Cancelled_Lines", lambda s: int(pd.to_numeric(s, errors="coerce").fillna(0).sum())),
    ).reset_index()
    po_level["Status_Breakdown"] = g["Status"].apply(status_breakdown).values

    summary_series = pd.concat([
        merged["Status"],
        pd.Series(["Lynx有但采购合同缺失"] * len(only_lynx))
    ], ignore_index=True)

    summary = summary_series.value_counts().reset_index()
    summary.columns = ["Category", "Count"]
    summary["Percent"] = (summary["Count"] / summary["Count"].sum()).round(6)

    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        summary.to_excel(writer, sheet_name="Summary", index=False)
        po_level.to_excel(writer, sheet_name="PO_Level", index=False)
        item_detail.to_excel(writer, sheet_name="Item_Level_Detail", index=False)
        mismatches.to_excel(writer, sheet_name="Mismatches", index=False)

        for sn in ["Summary", "PO_Level", "Item_Level_Detail", "Mismatches"]:
            ws = writer.book[sn]
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions


# ---------------- GUI ----------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("TARGET 核对工具（Lynx ↔ 采购合同；FF-7天）")
        root.geometry("1020x380")

        self.lynx_path = tk.StringVar()
        self.contract_path = tk.StringVar()
        self.out_dir = tk.StringVar(value=os.path.join(os.path.expanduser("~"), "Desktop"))
        self.out_name = tk.StringVar(value="TARGET_核对结果_PO+产品号_采购合同.xlsx")
        self.apply_cancel = tk.BooleanVar(value=True)

        frm = tk.Frame(root, padx=14, pady=14)
        frm.pack(fill="both", expand=True)
        frm.grid_columnconfigure(1, weight=1)

        tk.Label(frm, text="第一个文件（Lynx PO Extract：.csv / .xlsx）:").grid(row=0, column=0, sticky="w")
        tk.Entry(frm, textvariable=self.lynx_path, width=92).grid(row=0, column=1, sticky="we")
        tk.Button(frm, text="选择…", command=self.pick_lynx).grid(row=0, column=2, padx=8)

        tk.Label(frm, text="第二个文件（采购合同/采购计划）:").grid(row=1, column=0, sticky="w", pady=8)
        tk.Entry(frm, textvariable=self.contract_path, width=92).grid(row=1, column=1, sticky="we")
        tk.Button(frm, text="选择…", command=self.pick_contract).grid(row=1, column=2, padx=8)

        tk.Label(frm, text="输出文件夹:").grid(row=2, column=0, sticky="w")
        tk.Entry(frm, textvariable=self.out_dir, width=92).grid(row=2, column=1, sticky="we")
        tk.Button(frm, text="选择…", command=self.pick_out_dir).grid(row=2, column=2, padx=8)

        tk.Label(frm, text="输出文件名:").grid(row=3, column=0, sticky="w", pady=8)
        tk.Entry(frm, textvariable=self.out_name, width=60).grid(row=3, column=1, sticky="w")

        tk.Checkbutton(
            frm,
            text="取消行数量视为0（看 PO_STATUS/PO_LINE_STATUS 是否含 cancel）",
            variable=self.apply_cancel
        ).grid(row=4, column=1, sticky="w", pady=4)

        tk.Button(frm, text="开始核对并生成结果", height=2, command=self.run).grid(row=5, column=1, sticky="w", pady=14)

        tip = (
            "Key：PO_NO + KMART_KEYCODE  ↔  客户合同 + 产品编号(括号前)\n"
            "日期：FF_DATE - 7 天  ↔  交货日期（只比日期，FF_DATE按 dd/mm/yyyy 解析）\n"
            "数量：SUM(ORDER_QTY) by PO+产品  ↔  合同数量\n"
            "（已增强 CSV 读取：兼容列数不一致，避免 MultiIndex 造成取消标记变 NaN）"
        )
        tk.Label(frm, text=tip, fg="#333").grid(row=6, column=0, columnspan=3, sticky="w")

    def pick_lynx(self):
        p = filedialog.askopenfilename(
            title="选择 Lynx PO Extract（CSV 或 Excel）",
            filetypes=[("Lynx 文件", "*.csv *.xlsx *.xls"), ("CSV", "*.csv"), ("Excel", "*.xlsx *.xls")]
        )
        if p:
            self.lynx_path.set(p)

    def pick_contract(self):
        p = filedialog.askopenfilename(title="选择 采购合同/采购计划（Excel）", filetypes=[("Excel", "*.xlsx *.xls")])
        if p:
            self.contract_path.set(p)

    def pick_out_dir(self):
        p = filedialog.askdirectory(title="选择输出文件夹")
        if p:
            self.out_dir.set(p)

    def run(self):
        lynx = self.lynx_path.get().strip()
        contract = self.contract_path.get().strip()
        out_dir = self.out_dir.get().strip()
        out_name = self.out_name.get().strip()
        apply_cancel_rule = bool(self.apply_cancel.get())

        if not lynx or not os.path.exists(lynx) or not lynx.lower().endswith(SUPPORTED_EXTS):
            messagebox.showerror("错误", "请选择有效的第一个文件（Lynx：.csv / .xlsx）。")
            return
        if not contract or not os.path.exists(contract) or not contract.lower().endswith((".xlsx", ".xls")):
            messagebox.showerror("错误", "请选择有效的第二个 Excel 文件（采购合同/采购计划）。")
            return
        if not out_dir or not os.path.isdir(out_dir):
            messagebox.showerror("错误", "请选择有效的输出文件夹。")
            return
        if not out_name.lower().endswith(".xlsx"):
            out_name += ".xlsx"

        out_path = os.path.join(out_dir, out_name)

        try:
            reconcile(lynx, contract, out_path, apply_cancel_rule=apply_cancel_rule)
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
