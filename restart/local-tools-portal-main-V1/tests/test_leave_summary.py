from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tool_library" / "scripts" / "请假精简明细.py"
SPEC = importlib.util.spec_from_file_location("leave_summary_script", SCRIPT_PATH)
leave_summary_script = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(leave_summary_script)


class LeaveSummaryScriptTest(unittest.TestCase):
    def test_build_leave_summary_groups_rows_like_compact_table(self) -> None:
        with tempfile.TemporaryDirectory(prefix="leave-summary-test-") as tmp:
            source_path = Path(tmp) / "请假导出.xlsx"
            output_path = Path(tmp) / "请假精简明细.xlsx"

            workbook = Workbook()
            worksheet = workbook.active
            worksheet.append(["发起人姓名", "请假类型", "时长", "开始时间", "结束时间", "审批状态"])
            worksheet.append(["吴馨怡", "病假", "1.85小时", "2026-06-08 16:39", "2026-06-08 18:30", "已同意"])
            worksheet.append(["朱栋儿", "事假", "3小时", "2026-06-02 08:30", "2026-06-02 11:30", "已同意"])
            worksheet.append(["李珊珊", "病假", "3小时", "2026-06-09 14:30", "2026-06-09 17:30", "已同意"])
            worksheet.append(["李锟", "事假", "3小时", "2026-06-10 15:30", "2026-06-10 18:30", "已同意"])
            worksheet.append(["李锟", "事假", "1小时", "2026-06-12 09:30", "2026-06-12 10:30", "已同意"])
            worksheet.append(["李锟", "丧假", "1天", "2026-06-15", "2026-06-15", "已同意"])
            worksheet.append(["王寅", "调休", "7.5小时", "2026-04-28 08:30", "2026-04-28 17:30", "已同意"])
            worksheet.append(["王寅", "年假", "1天", "2026-05-14 上午", "2026-05-14 下午", "已同意"])
            worksheet.append(["李四", "事假", "9小时", "2026-05-15 08:30", "2026-05-15 17:30", "已撤销"])
            worksheet.append(["赵五", "病假", "3小时", "2026-05-16 08:30", "2026-05-16 11:30", "拒绝"])
            workbook.save(source_path)

            leave_summary_script.build_leave_summary(source_path, output_path)

            result_workbook = load_workbook(output_path, data_only=False)
            try:
                sheet = result_workbook["精简明细"]
                rows = [
                    [sheet.cell(row=row, column=column).value for column in range(1, 7)]
                    for row in range(1, sheet.max_row + 1)
                ]
                merged_ranges = {str(cell_range) for cell_range in sheet.merged_cells.ranges}
            finally:
                result_workbook.close()

            self.assertEqual(
                rows,
                [
                    ["姓名", "请假类型", "合计时长", "时长", "开始时间", "结束时间"],
                    ["吴馨怡", "病假", "1.85小时", "1.85小时", "2026-06-08 16:39", "2026-06-08 18:30"],
                    ["朱栋儿", "事假", "3小时", "3小时", "2026-06-02 08:30", "2026-06-02 11:30"],
                    ["李珊珊", "病假", "3小时", "3小时", "2026-06-09 14:30", "2026-06-09 17:30"],
                    ["李锟", "事假", "4小时", "3小时", "2026-06-10 15:30", "2026-06-10 18:30"],
                    [None, None, None, "1小时", "2026-06-12 09:30", "2026-06-12 10:30"],
                    [None, "丧假", "1天", "1天", "2026-06-15", "2026-06-15"],
                    ["王寅", "调休", "7.5小时", "7.5小时", "2026-04-28 08:30", "2026-04-28 17:30"],
                    [None, "年假", "1天", "1天", "2026-05-14 上午", "2026-05-14 下午"],
                ],
            )
            self.assertEqual(merged_ranges, {"A5:A7", "B5:B6", "C5:C6", "A8:A9"})


if __name__ == "__main__":
    unittest.main()
