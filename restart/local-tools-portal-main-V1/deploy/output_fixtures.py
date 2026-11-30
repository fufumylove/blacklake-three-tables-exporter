"""Synthetic Office fixtures shared by tests and conversion acceptance."""
import io
from openpyxl import Workbook


def completed_formula_template() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "复合物料"
    sheet.merge_cells("A1:O1")
    sheet["A1"] = "测试报价"
    sheet["A3"] = "基本信息"
    sheet["A8"] = "主料信息"
    headers = (
        "物料编号", "材料", "颜色", "幅宽", "总用量", "损耗", "实际用量", "单价", "小计",
        "部位名称", "长", "宽", "件数", "用量/㎡", "真实用量", "备注", "__主料分组标记",
    )
    for column, value in enumerate(headers, start=1):
        sheet.cell(row=9, column=column).value = value

    sheet["B10"] = "主体面料"
    sheet["D10"] = 147
    sheet["F10"] = 0.05
    sheet["H10"] = 9.2
    sheet["J10"] = "侧片"
    sheet["K10"] = 10
    sheet["L10"] = 20
    sheet["M10"] = 1
    sheet["P10"] = "前幅压模"
    sheet["J11"] = "前片"
    sheet["K11"] = 5
    sheet["L11"] = 20
    sheet["M11"] = 2
    sheet["H11"] = '=IFERROR(IF(B11="","",0),"")'
    sheet["B12"] = "包边织带"
    sheet["F12"] = 0.05
    sheet["H12"] = 0.13
    sheet["J12"] = "拉尾"
    sheet["K12"] = 10
    sheet["M12"] = 1
    sheet["P12"] = "直切"

    for row in range(10, 16):
        sheet.cell(row=row, column=5).value = f'=IF(Q{row}<>ROW(),"",SUMIF($Q$10:$Q$15,Q{row},$O$10:$O$15))'
        sheet.cell(row=row, column=7).value = f'=IFERROR(E{row}*(1+F{row}),"")'
        sheet.cell(row=row, column=9).value = f'=IFERROR(G{row}*H{row},"")'
        sheet.cell(row=row, column=14).value = f'=IFERROR(K{row}*L{row}*M{row}/10000,0)'
        sheet.cell(row=row, column=15).value = '=0'
        sheet.cell(row=row, column=17).value = f'=IF(B{row}<>"",ROW(),Q{row - 1})'

    sheet["A16"] = "配件信息"
    sheet["A17"] = "物料编号"
    sheet["B17"] = "物料品名"
    sheet["B18"] = "洗标"
    sheet["E18"] = 1
    sheet["F18"] = 0.01
    sheet["H18"] = 0.025
    sheet["G18"] = '=IFERROR(E18*(1+F18),"")'
    sheet["I18"] = '=IFERROR(G18*H18,"")'
    sheet["B19"] = "透明胶带"
    sheet["E19"] = '=IFERROR((2*D24+C24+7*6)*2/100/F24,"")'
    sheet["F19"] = '=IF(E19="","",3%)'
    sheet["G19"] = '=IFERROR(E19*(1+F19),"")'
    sheet["H19"] = '=IF(E19="","",3.8/100)'
    sheet["I19"] = '=IFERROR(G19*H19,"")'

    sheet["A20"] = "装箱信息"
    sheet["A21"] = "物料编号"
    sheet["B21"] = "物料品名"
    sheet["C22"] = "长/前宽"
    sheet["D22"] = "宽/深度"
    sheet["E22"] = "高/后高"
    sheet["B23"] = "展示盒"
    sheet["C23"] = 20
    sheet["D23"] = 10
    sheet["E23"] = 15
    sheet["F23"] = 5
    sheet["G23"] = 0.02
    sheet["H23"] = '=IFERROR(C23*G23,"")'
    sheet["I23"] = '=IFERROR(H23/F23,"")'
    sheet["B24"] = "纸箱"
    sheet["C24"] = 40
    sheet["D24"] = 30
    sheet["E24"] = 20
    sheet["F24"] = 5
    sheet["G24"] = 7
    sheet["H24"] = '=IFERROR(C24*G24,"")'
    sheet["I24"] = '=IFERROR(H24/F24,"")'

    sheet["A25"] = "物料合计"
    sheet["I25"] = '=IFERROR(SUM(I10:I24),"")'
    sheet["A26"] = "制作成本"
    sheet["A27"] = "工序"
    sheet["H27"] = "品类"
    sheet["A28"] = "裁剪"
    sheet["H28"] = "物料总成"
    sheet["J28"] = '=IFERROR(I25,"")'
    sheet["H29"] = "运费"
    sheet["J29"] = '=IFERROR(C24*D24*E24/1000000/F24*80,"")'
    sheet["H30"] = "刀模"
    sheet["J30"] = 1
    sheet["A31"] = "小计"
    sheet["B31"] = 3.3
    sheet["H31"] = "人工"
    sheet["J31"] = '=B31'
    sheet["H32"] = "报价"
    sheet["J32"] = '=IFERROR(1.1*SUM(J28:J30)+2.2*J31,0)'
    sheet["S29"] = "外发："
    sheet["S30"] = "材料总成："
    sheet["T30"] = '=SUM(J28:J30)'
    sheet["S31"] = "人工总成："
    sheet["T31"] = '=B31*1.5'
    sheet["S32"] = "合计："
    sheet["T32"] = '=SUM(T30:T31)'

    workbook.create_sheet("用量")["A1"] = "输出不保留辅助工作表"
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()

