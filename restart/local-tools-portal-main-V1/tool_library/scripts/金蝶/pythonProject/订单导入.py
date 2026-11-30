import argparse
import re
from pathlib import Path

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


def open_file():
    if not TK_AVAILABLE or tk is None or filedialog is None:
        raise RuntimeError("当前环境无法打开文件选择框，请直接传入 --input。")

    root = tk.Tk()
    root.withdraw()  # 隐藏Tkinter的主窗口
    root.lift()
    root.attributes('-topmost', True)
    root.update()

    try:
        file_path = filedialog.askopenfilename(
            parent=root,
            filetypes=[("Excel files", "*.xlsx")]
        )  # 只允许选择Excel文件
    finally:
        root.attributes('-topmost', False)
        root.destroy()

    if file_path:  # 如果用户选择了文件，返回文件路径
        return file_path
    else:
        return None


def remove_brackets(s):
    matched = re.findall(r'\(.*?\)', s)
    print("Matched: ", matched)
    return re.sub(r'\(.*?\)', '', s)


def match_codes(name):
    code_name_dict = {'DECOR': 'CST007',
                      'Diset': 'CST006',
                      'Jumbo': 'CST005',

                      'KMART 040': 'CST001',
                      'KMART 040（KH)': 'CST040',
                      'KMART 040（KH）': 'CST040',
                      'KMART 040（TH）': 'CST042',
                      'KMART GLOBAL': 'CST034',
                      'KMART 076': "CST045",
                      'KMART 038': "CST018",

                      'KMART 017': 'CST002',
                      'KMART 017（KH）': 'CST043',

                      'TARGET 040': 'CST036',
                      'TARGET 040（KH）': 'CST041',
                      'TARGET 017': 'CST044',
                      'TARGET 038': 'CST038',

                      'Sainsbury': 'CST017',
                      'WLG': 'CST016',

                      'Galt': 'CST015',
                      'Galt（Gardens）': 'CST025',
                      'GALT（Argos）': 'CST030',
                      'Galt（The Works）': 'CST024',

                      'DUJARDIN': 'CST032',
                      '协诚': 'CST011',
                      'AH': 'CST049',
                      '甬顺': 'CST035',
                      'Euro Toys': 'CST020'

                      }
    if name in code_name_dict:
        return code_name_dict[name]
    else:
        return None


# 分割处理并保留前导零
def keep_leading_zeros(product_code):
    product_code_str = str(product_code)  # 确保转换为字符串
    return product_code_str.split('（')[0]


def kh_order_mask(df):
    customer = df['客户简称'].fillna('').astype(str).str.upper()
    contract = df['销售合同'].fillna('').astype(str).str.upper()
    return customer.str.contains('KH', na=False, regex=False) | contract.str.contains('KH', na=False, regex=False)


def output_excel(df):
    columns_list = ['单据编号', '单据日期', '客户.编码', '客户.名称', '业务员',
                    '币别.名称', '交货日期', 'PO Number',
                    '合同备注', '商品.编码', '商品.名称',
                    '单位.名称', '数量', '含税单价',
                    '增值税税率', '税额', '商品名称', '交货日期表体']

    head_df = pd.DataFrame(columns=columns_list)
    head_df.loc[0, '单据编号'] = '销售订单 # sal_bill_order'
    head_df.loc[0, '商品.编码'] = '商品分录 # material_entity'
    head_df.loc[1, '单据编号'] = '请将鼠标移到灰色标题行查看字段录入要求'
    head_df.loc[1, 'PO Number'] = 'custom_field__1__3vmmhcgdzq40'
    head_df.loc[1, '合同备注'] = 'custom_field__1__41qqhp3xxiwj'
    head_df.loc[1, '交货日期'] = 'custom_field__3__493sr4wxfzhl'
    head_df.loc[1, '交货日期表体'] = 'custom_entity_field__3__4xrmxqskxlce'

    head_df.loc[2] = ['*单据编号 # billno', '*单据日期 # billdate', '*客户.编码 # customerid.number',
                      '客户.名称 # customerid.name', '业务员.名称 # empid.name',
                      '*币别.名称  # currencyid.name', '交货日期 # custom_field__3__493sr4wxfzhl',
                      '*PO Number # custom_field__1__3vmmhcgdzq40',
                      '单据备注 # remark', '*商品.编码 # materialid.number',
                      '商品.名称 # materialid.name',
                      '*单位.名称  # unit.name', '*数量 # qty', '含税单价 # taxprice',
                      '增值税税率（ % ）  # cess', '税额 # taxamount', '商品.名称 # materialid.name',
                      '交货日期（表体） # custom_entity_field__3__4xrmxqskxlce']

    df_new = pd.DataFrame(columns=columns_list)
    df_new['单据编号'] = df['销售合同']
    df_new['单据日期'] = df['合同日期']
    df_new['客户.名称'] = df['客户简称']
    df_new['交货日期'] = df['交货日期']
    df_new['交货日期表体'] = df['交货日期']
    df_new['PO Number'] = df['客户合同']
    df_new['合同备注'] = df['合同备注']
    df_new['商品.编码'] = df['产品编号'].apply(keep_leading_zeros)
    df_new['数量'] = df['合同数量']
    df_new['商品名称'] = df['中文品名']

    # 定值
    df_new['币别.名称'] = '人民币'
    df_new['单位.名称'] = '个'
    df_new['含税单价'] = 1

    # 处理异常数据
    df_new = df_new[df_new['数量'] != 0]
    df_new['客户.编码'] = df_new['客户.名称'].apply(match_codes)

    df_out = pd.concat([head_df, df_new], ignore_index=True)

    return df_out


def generate_order_import(file_path: str | Path, output_dir: str | Path) -> list[Path]:
    df = pd.read_excel(file_path, dtype={'产品编号': str})
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # 填充'厂商简称'列中的空白值为'Na'
    df['厂商简称'] = df['厂商简称'].fillna('Na')

    # 筛选润植，酷景
    filtered_df = df[(df['厂商简称'] == '润植嘉奇')
                     | (df['厂商简称'] == '润植东来')
                     | (df['厂商简称'] == '凝优')
                     | (df['厂商简称'] == '酷景')
                     | (df['厂商简称'] == '震裕')
                     | (df['厂商简称'] == '大不同')
    ]


    # 拆开 KH 订单：客户简称或销售合同任一字段包含 KH 都进入 KH 文件。
    kh_mask = kh_order_mask(filtered_df)
    df_KH = filtered_df[kh_mask]
    df_no_KH = filtered_df[~kh_mask]
    # 导出
    generated_files: list[Path] = []

    df_KH = output_excel(df_KH)
    kh_output = output_dir / "KH订单导入.xlsx"
    df_KH.to_excel(kh_output, index=False, header=False)
    generated_files.append(kh_output)

    df_no_KH = output_excel(df_no_KH)
    normal_output = output_dir / "订单导入.xlsx"
    df_no_KH.to_excel(normal_output, index=False, header=False)
    generated_files.append(normal_output)

    # 获取厂商简称相关列中为'Na'的行
    na_df = df[df['厂商简称'] == 'Na']

    # 检查na_df是否为空
    if not na_df.empty:
        df_na_out = output_excel(na_df)
        na_output = output_dir / "na订单导入.xlsx"
        df_na_out.to_excel(na_output, index=False, header=False)
        generated_files.append(na_output)

    return generated_files


def parse_args():
    parser = argparse.ArgumentParser(description="生成订单导入 Excel 文件。")
    parser.add_argument("--input", dest="input_file", help="订单源 Excel 文件路径")
    parser.add_argument("--output-dir", dest="output_dir", help="结果输出文件夹")
    return parser.parse_args()


def main():
    args = parse_args()

    if args.input_file:
        file_path = args.input_file
        output_dir = args.output_dir or str(Path(file_path).expanduser().resolve().parent / "订单导入结果")
    else:
        if not TK_AVAILABLE:
            raise SystemExit("当前环境没有 tkinter，请通过 --input 传入文件路径运行。")
        file_path = open_file()
        if not file_path:
            if messagebox is not None:
                messagebox.showinfo("提示", "未选择文件")
            else:
                print("未选择文件")
            return
        output_dir = str(Path(file_path).expanduser().resolve().parent / "订单导入结果")

    generated_files = generate_order_import(file_path, output_dir)
    print("finish!")
    for path in generated_files:
        print(path)


if __name__ == '__main__':
    main()
