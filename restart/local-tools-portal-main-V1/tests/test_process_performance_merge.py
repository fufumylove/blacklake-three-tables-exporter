from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest

from flask import Flask, Response
from openpyxl import Workbook, load_workbook

from portal_tools.miscellaneous.routes import MiscellaneousRouteDeps, register_miscellaneous_routes
from processors.process_performance_merge import merge_process_performance_workbooks


EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _workbook_bytes(headers: list[str], rows: list[list[object]], title: str) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def _process_bytes() -> bytes:
    return _workbook_bytes(
        ["序号", "工序编号", "工序名称", "报工权限"],
        [
            [1, "P1-A01", "包装.吹灰-测试（红）", "所有人"],
            [2, "P1-A02", "剪线-测试（红）", "所有人"],
            [3, "P2-A01", "装箱-测试（蓝）", "所有人"],
        ],
        "工序导出",
    )


def _performance_bytes() -> bytes:
    return _workbook_bytes(
        ["序号", "产品编号", "产品名称", "工序名称", "工资单价（元）", "更新时间"],
        [
            [1, "P1", "测试产品", "包装+吹灰-测试（红）", 0, "2026-01-01 09:00:00"],
            [2, "P1", "测试产品", "包装+吹灰-测试（红）", 1.25, "2026-02-01 09:00:00"],
            [3, "P1", "测试产品", "剪线-测试（红）", 0, "2026-02-01 09:00:00"],
        ],
        "绩效工资配置导出",
    )


class ProcessPerformanceMergeProcessorTests(unittest.TestCase):
    def test_merges_using_salary_rules_and_writes_three_sheets_without_statistics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="process-performance-merge-") as tmpdir:
            root = Path(tmpdir)
            process_path = root / "工序.xlsx"
            performance_path = root / "绩效.xlsx"
            process_path.write_bytes(_process_bytes())
            performance_path.write_bytes(_performance_bytes())

            result = merge_process_performance_workbooks(process_path, performance_path)

        self.assertEqual(result.process_rows, 3)
        self.assertEqual(result.matched_rows, 2)
        self.assertEqual(result.unmatched_rows, 1)
        self.assertEqual(result.duplicate_keys, 1)
        workbook = load_workbook(io.BytesIO(result.workbook_bytes), data_only=True)
        self.assertEqual(workbook.sheetnames, ["匹配结果", "未匹配工序", "绩效重复配置"])
        match_sheet = workbook["匹配结果"]
        headers = [cell.value for cell in match_sheet[1]]
        first_row = {header: match_sheet.cell(2, index + 1).value for index, header in enumerate(headers)}
        self.assertEqual(headers, [
            "序号", "工序编号", "工序名称", "工资单价（元）", "匹配状态",
            "未匹配原因", "相近绩效工序建议", "绩效配置行数", "绩效单价候选",
            "绩效处理说明", "绩效更新时间",
        ])
        self.assertEqual(first_row["工序编号"], "P1-A01")
        self.assertEqual(first_row["工序名称"], "包装.吹灰-测试（红）")
        self.assertEqual(first_row["工资单价（元）"], 1.25)
        self.assertEqual(first_row["绩效处理说明"], "重复配置同时存在 0 和非 0 单价，优先保留非 0 单价")
        self.assertEqual(match_sheet.max_row, 4)
        price_column = headers.index("工资单价（元）") + 1
        status_column = headers.index("匹配状态") + 1
        self.assertEqual(match_sheet.cell(3, price_column).value, 0)
        self.assertEqual(match_sheet.cell(3, status_column).value, "已匹配")
        self.assertIsNone(match_sheet.cell(4, price_column).value)
        self.assertEqual(match_sheet.cell(4, status_column).value, "未匹配")
        unmatched_sheet = workbook["未匹配工序"]
        self.assertEqual([cell.value for cell in unmatched_sheet[1]], headers)
        self.assertEqual(unmatched_sheet.max_row, 2)
        self.assertEqual(unmatched_sheet.cell(2, 2).value, "P2-A01")
        self.assertIsNone(unmatched_sheet.cell(2, 4).value)
        self.assertEqual(workbook["绩效重复配置"].max_row, 2)
        self.assertEqual(workbook["绩效重复配置"].cell(2, 7).value, 1.25)
        workbook.close()

    def test_missing_required_header_is_reported_in_chinese(self) -> None:
        bad_performance = _workbook_bytes(
            ["序号", "产品编号", "产品名称", "工序名称", "更新时间"],
            [[1, "P1", "测试产品", "剪线", "2026-01-01 09:00:00"]],
            "绩效工资配置导出",
        )
        with tempfile.TemporaryDirectory(prefix="process-performance-invalid-") as tmpdir:
            root = Path(tmpdir)
            process_path = root / "工序.xlsx"
            performance_path = root / "绩效.xlsx"
            process_path.write_bytes(_process_bytes())
            performance_path.write_bytes(bad_performance)
            with self.assertRaisesRegex(ValueError, "绩效工资配置文件缺少必要列：工资单价（元）"):
                merge_process_performance_workbooks(process_path, performance_path)


class ProcessPerformanceMergeRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[dict[str, object]] = []
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY="process-performance-test")
        self.app.add_url_rule(
            "/tools/<tool_id>",
            endpoint="tool_page",
            view_func=lambda tool_id: tool_id,
        )

        def save_upload(upload, target_dir: Path, _label: str) -> Path:
            target_dir.mkdir(parents=True, exist_ok=True)
            path = target_dir / Path(upload.filename).name
            upload.save(path)
            return path

        def send_bytes(payload: bytes, *, download_name: str, mimetype: str):
            return Response(
                payload,
                mimetype=mimetype,
                headers={"Content-Disposition": f'attachment; filename="{download_name}"'},
            )

        register_miscellaneous_routes(
            self.app,
            MiscellaneousRouteDeps(
                set_audit_context=lambda **_kwargs: None,
                save_uploaded_workbook=save_upload,
                record_tool_run_event=lambda **kwargs: self.events.append(kwargs),
                send_archived_bytes=send_bytes,
            ),
        )
        self.client = self.app.test_client()

    def test_route_downloads_merge_and_records_counts(self) -> None:
        response = self.client.post(
            "/run/process-performance-merge",
            data={
                "process_file": (io.BytesIO(_process_bytes()), "工序.xlsx"),
                "performance_file": (io.BytesIO(_performance_bytes()), "绩效工资配置.xlsx"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, EXCEL_MIMETYPE)
        self.assertIn("工序绩效合并结果.xlsx", response.headers["Content-Disposition"])
        workbook = load_workbook(io.BytesIO(response.data), data_only=True)
        self.assertEqual(workbook.sheetnames, ["匹配结果", "未匹配工序", "绩效重复配置"])
        workbook.close()
        self.assertEqual(self.events[-1]["status"], "success")
        self.assertEqual(self.events[-1]["metadata"]["matched_rows"], 2)

    def test_route_reports_missing_performance_file(self) -> None:
        response = self.client.post(
            "/run/process-performance-merge",
            data={"process_file": (io.BytesIO(_process_bytes()), "工序.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/tools/process_performance_merge"))
        self.assertIn("请先选择绩效工资配置文件", self.events[-1]["error_message"])


if __name__ == "__main__":
    unittest.main()
