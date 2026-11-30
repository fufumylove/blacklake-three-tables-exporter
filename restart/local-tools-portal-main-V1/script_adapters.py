from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import Any


def _runner_python() -> Path:
    override = os.environ.get("PORTAL_SCRIPT_RUNNER_PYTHON")
    if override:
        return Path(override).expanduser().absolute()

    required_modules = ("pandas", "openpyxl")
    if all(importlib.util.find_spec(module_name) is not None for module_name in required_modules):
        return Path(sys.executable).absolute()

    project_venv_python = Path(__file__).resolve().parent / ".venv" / "bin" / "python"
    if project_venv_python.exists():
        return project_venv_python.absolute()

    return Path(sys.executable).absolute()


RUNNER_PYTHON = _runner_python()

OUTPUT_KEYWORDS = ("输出", "保存", "结果", "导出")
HOST_GUI_PATTERNS = (
    "selectROI(",
    "cv2.selectROI(",
    "cv2.imshow(",
    "namedWindow(",
    "cv2.namedWindow(",
    "waitKey(",
    "cv2.waitKey(",
)


MANUAL_ADAPTERS: dict[str, dict[str, Any]] = {
    "小工单/pythonProject/合并工序和绩效/合并工序和绩效.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传工序、绩效工资配置、生产报表，先做三方核对；如果生产报表有未匹配工序，就在网页里临时补这一次的工价，全部对应成功后再按员工分别工资，最后还能上传修改后的工资工作簿生成双栏总表。",
        "action_label": "开始工资核算",
        "fields": [
            {"name": "process_file", "kind": "file", "label": "工序文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "performance_file", "kind": "file", "label": "绩效工资配置文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "report_file", "kind": "file", "label": "生产报表文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "merge_process_and_performance",
            "args": [
                {"source": "field", "field": "process_file", "type": "path_obj"},
                {"source": "field", "field": "performance_file", "type": "path_obj"},
                {"source": "field", "field": "report_file", "type": "path_obj"},
                {"source": "output_directory", "dirname": "工资核算第一步_三方核对结果", "type": "path_obj"},
            ],
        },
    },
    "小工单/pythonProject/算工资/1.员工报表简化格式.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传员工报表和工序绩效表，生成简化后的报工 Excel。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "report_file", "kind": "file", "label": "员工报表文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "process_performance_file", "kind": "file", "label": "工序添加绩效文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "simplify_employee_report",
            "args": [
                {"source": "field", "field": "report_file", "type": "path_obj"},
                {"source": "field", "field": "process_performance_file", "type": "path_obj"},
                {"source": "output_directory", "dirname": "工资核算_员工报表简化格式", "type": "path_obj"},
            ],
        },
    },
    "小工单/pythonProject/算工资/2.员工报表分组核算工资.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传员工报表和工序绩效表，按部门生成工资核算文件夹。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "report_file", "kind": "file", "label": "员工报表文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "process_performance_file", "kind": "file", "label": "工序添加绩效文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "calculate_grouped_salary",
            "args": [
                {"source": "field", "field": "report_file", "type": "path_obj"},
                {"source": "field", "field": "process_performance_file", "type": "path_obj"},
                {"source": "output_directory", "dirname": "工资核算_分组结果", "type": "path_obj"},
            ],
        },
    },
    "小工单/pythonProject/算工资/4.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传工资工作簿，生成双栏排版后的输出文件。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "workbook_file", "kind": "file", "label": "工资工作簿", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "merge_salary_workbook",
            "args": [
                {"source": "field", "field": "workbook_file", "type": "path_obj"},
                {"source": "output_file", "filename": "工资表双栏合并.xlsx", "type": "path_obj"},
            ],
        },
    },
    "BOM转换.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传一份 BOM 文件，生成可直接导入金蝶的模板 Excel，下载文件会按“产品编号_产品描述_导入模板”命名。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "source_file", "kind": "file", "label": "BOM 文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "cli",
            "args": [
                {"source": "field", "field": "source_file", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "BOM导入模板.xlsx", "type": "path_str"},
            ],
        },
    },
    "小工单/黑湖三表导出.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传工价表，选择需要生成的表并下载结果。",
        "action_label": "生成所选文件",
        "fields": [
            {"name": "input_file", "kind": "file", "label": "工价表文件", "required": True, "accept": ".xlsx"},
            {
                "name": "export_tables",
                "kind": "checkbox_group",
                "label": "需要生成的表",
                "required": True,
                "default": ["process"],
                "help": "默认只生成工序表；需要工艺路线表或绩效表时再勾选。",
                "options": [
                    {"value": "process", "label": "工序表", "description": "按工价表生成工序明细"},
                    {"value": "route", "label": "工艺路线表", "description": "按章节生成工艺路线"},
                    {"value": "performance", "label": "绩效表", "description": "按工序生成绩效表"},
                ],
            },
        ],
        "runner": {
            "mode": "cli",
            "args": [
                "--input",
                {"source": "field", "field": "input_file", "type": "path_str"},
                "--output-dir",
                {"source": "output_directory", "dirname": "黑湖三表导出结果", "type": "path_str"},
                "--tables",
                {"source": "field", "field": "export_tables", "type": "text_list"},
            ],
        },
    },
    "请假精简明细.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传请假导出 Excel，保留原始明细并新增「精简明细」工作表，自动排除已撤销或被拒绝的记录。",
        "action_label": "生成精简明细",
        "fields": [
            {"name": "leave_file", "kind": "file", "label": "请假导出 Excel", "required": True, "accept": ".xlsx,.xlsm"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "build_leave_summary",
            "args": [
                {"source": "field", "field": "leave_file", "type": "path_obj"},
                {"source": "output_file", "filename": "请假精简明细.xlsx", "type": "path_obj"},
            ],
        },
    },
    "KMART订单核对.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传 PO 报表和采购计划，直接生成 KMART 核对结果。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "po_file", "kind": "file", "label": "第一个文件（PO 报表）", "required": True, "accept": ".xlsx,.xls"},
            {"name": "plan_file", "kind": "file", "label": "第二个文件（采购计划）", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "reconcile",
            "args": [
                {"source": "field", "field": "po_file", "type": "path_str"},
                {"source": "field", "field": "plan_file", "type": "path_str"},
                {"source": "output_file", "filename": "Kmart_核对结果_PO+产品号.xlsx", "type": "path_str"},
            ],
        },
    },
    "Target订单核对.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传 Lynx 提取表和采购合同，生成 Target 核对结果。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "lynx_file", "kind": "file", "label": "第一个文件（Lynx / PO 提取表）", "required": True, "accept": ".xlsx,.xls,.csv"},
            {"name": "contract_file", "kind": "file", "label": "第二个文件（采购合同）", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "reconcile",
            "args": [
                {"source": "field", "field": "lynx_file", "type": "path_str"},
                {"source": "field", "field": "contract_file", "type": "path_str"},
                {"source": "output_file", "filename": "Target_订单核对结果.xlsx", "type": "path_str"},
            ],
            "kwargs": {
                "apply_cancel_rule": {"source": "literal", "value": True, "type": "literal"},
            },
        },
    },
    "金蝶/pythonProject/订单导入.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传订单源文件，自动生成订单导入结果并直接下载。",
        "action_label": "生成所选文件",
        "fields": [
            {"name": "input_file_1", "kind": "file", "label": "订单源文件", "required": True, "accept": ".xlsx,.xls"},
            {
                "name": "export_files",
                "kind": "checkbox_group",
                "label": "需要导出的文件",
                "required": True,
                "default": ["订单导入.xlsx"],
                "help": "默认只导出普通订单导入文件；KH 或空厂商文件需要时再勾选。",
                "options": [
                    {
                        "value": "订单导入.xlsx",
                        "label": "订单导入.xlsx",
                        "description": "普通非 KH 订单",
                    },
                    {
                        "value": "KH订单导入.xlsx",
                        "label": "KH订单导入.xlsx",
                        "description": "客户简称或销售合同包含 KH 的订单",
                    },
                    {
                        "value": "na订单导入.xlsx",
                        "label": "na订单导入.xlsx",
                        "description": "厂商简称为空的订单",
                    },
                ],
            },
        ],
        "download": {
            "flatten_archive": True,
            "include_archive_log": False,
            "selection_field": "export_files",
            "allowed_filenames": ["订单导入.xlsx", "KH订单导入.xlsx", "na订单导入.xlsx"],
            "require_selection": True,
        },
        "runner": {
            "mode": "cli",
            "args": [
                "--input",
                {"source": "field", "field": "input_file_1", "type": "path_str"},
                "--output-dir",
                {"source": "output_directory", "dirname": "订单导入结果", "type": "path_str"},
            ],
        },
    },
    "金蝶/pythonProject/订单更新详细核对.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传采购计划和金蝶销售订单引出列表，先按订单导入脚本生成应有销售订单明细，再输出需要新增、修改、删除或核实的详细差异。",
        "action_label": "生成核对结果",
        "fields": [
            {"name": "purchase_plan_file", "kind": "file", "label": "采购计划文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "sales_export_file", "kind": "file", "label": "金蝶销售订单引出列表", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "cli",
            "args": [
                "--purchase-plan",
                {"source": "field", "field": "purchase_plan_file", "type": "path_str"},
                "--sales-export",
                {"source": "field", "field": "sales_export_file", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "订单更新详细核对结果.xlsx", "type": "path_str"},
            ],
        },
    },
    "元翔对账.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传采购计划和元翔出运明细，生成不匹配清单。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "purchase_file", "kind": "file", "label": "采购计划文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "shipment_file", "kind": "file", "label": "元翔出运明细文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "vendor_name", "kind": "text", "label": "厂商简称", "required": False, "default": "元翔", "placeholder": "默认 元翔"},
        ],
        "runner": {
            "mode": "cli",
            "args": [
                "--cli",
                "--purchase",
                {"source": "field", "field": "purchase_file", "type": "path_str"},
                "--shipment",
                {"source": "field", "field": "shipment_file", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "元翔不匹配清单.xlsx", "type": "path_str"},
                "--vendor",
                {"source": "field", "field": "vendor_name", "type": "text"},
            ],
        },
    },
    "出货核对.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传两份出货相关 Excel，生成差异核对结果。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "file_a", "kind": "file", "label": "第一份文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "file_b", "kind": "file", "label": "第二份文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "reconcile",
            "args": [
                {"source": "field", "field": "file_a", "type": "path_str"},
                {"source": "field", "field": "file_b", "type": "path_str"},
                {"source": "output_file", "filename": "出货核对结果.xlsx", "type": "path_str"},
            ],
        },
    },
    "采购/订单更新快速版.py": {
        "kind": "callable",
        "mode_label": "网页运行",
        "summary": "上传采购计划和出货明细，按采购员或厂商筛选后生成订单更新结果并直接下载。",
        "action_label": "生成订单更新结果",
        "fields": [
            {"name": "purchase_file", "kind": "file", "label": "采购计划文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "shipment_file", "kind": "file", "label": "出货明细文件", "required": True, "accept": ".xlsx,.xls"},
            {
                "name": "purchasers",
                "kind": "text",
                "label": "分配采购员筛选",
                "required": False,
                "default": "",
                "placeholder": "多个值可用逗号分隔，例如 张三,李四",
            },
            {
                "name": "vendors",
                "kind": "text",
                "label": "厂商简称筛选",
                "required": False,
                "default": "",
                "placeholder": "多个值可用逗号分隔，例如 华南厂,东莞A厂",
            },
        ],
        "runner": {
            "mode": "callable",
            "callable_name": "run_comparison",
            "args": [
                {"source": "field", "field": "purchase_file", "type": "path_obj"},
                {"source": "field", "field": "shipment_file", "type": "path_obj"},
                {"source": "output_file", "filename": "订单更新结果.xlsx", "type": "path_obj"},
                {"source": "field", "field": "purchasers", "type": "text_list"},
                {"source": "field", "field": "vendors", "type": "text_list"},
            ],
        },
    },
    "质检/验货更新核对.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传老采购计划和新采购计划，核对哪些交期的订单新增、删除或关键内容改动。",
        "action_label": "生成验货更新核对结果",
        "fields": [
            {"name": "old_purchase_file", "kind": "file", "label": "老采购计划文件", "required": True, "accept": ".xlsx,.xls"},
            {"name": "new_purchase_file", "kind": "file", "label": "新采购计划文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "cli",
            "args": [
                "--old-plan",
                {"source": "field", "field": "old_purchase_file", "type": "path_str"},
                "--new-plan",
                {"source": "field", "field": "new_purchase_file", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "验货更新核对结果.xlsx", "type": "path_str"},
            ],
        },
    },
    "采购/规格书图片插入.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传 1 个规格书 Excel 和 5 张产品图，系统会自动识别视图并生成带图规格书工作簿。",
        "action_label": "生成带图规格书",
        "fields": [
            {"name": "workbook_file", "kind": "file", "label": "规格书 Excel 文件", "required": True, "accept": ".xlsx"},
            {
                "name": "image_files",
                "kind": "files",
                "label": "产品图片（请上传 5 张）",
                "required": True,
                "accept": ".jpg,.jpeg,.png,.bmp,image/*",
            },
        ],
        "runner": {
            "mode": "cli",
            "args": [
                "--workbook",
                {"source": "field", "field": "workbook_file", "type": "path_str"},
                "--images",
                {"source": "field", "field": "image_files", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "规格书_带图版本.xlsx", "type": "path_str"},
            ],
        },
    },
    "采购/生成雅森Kmart表.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "分别上传 Kmart 和 Target 两份总数据表，系统会自动合并雅森供应商数据并生成对应雅森表。",
        "action_label": "生成雅森表",
        "fields": [
            {
                "name": "kmart_source_file",
                "kind": "file",
                "label": "Kmart 总数据表",
                "required": True,
                "accept": ".xlsx,.xls,.xlsm",
            },
            {
                "name": "target_source_file",
                "kind": "file",
                "label": "Target 总数据表",
                "required": True,
                "accept": ".xlsx,.xls,.xlsm",
            },
        ],
        "runner": {
            "mode": "cli",
            "args": [
                "--kmart-source",
                {"source": "field", "field": "kmart_source_file", "type": "path_str"},
                "--target-source",
                {"source": "field", "field": "target_source_file", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "雅森Kmart表.xlsx", "type": "path_str"},
            ],
        },
    },
    "金蝶/pythonProject/BOM转换.py": {
        "kind": "cli",
        "mode_label": "网页运行",
        "summary": "上传一份 BOM 文件，生成可直接导入金蝶的模板 Excel，下载文件会按“产品编号_产品描述_导入模板”命名。",
        "action_label": "上传并运行",
        "fields": [
            {"name": "source_file", "kind": "file", "label": "BOM 文件", "required": True, "accept": ".xlsx,.xls"},
        ],
        "runner": {
            "mode": "cli",
            "args": [
                {"source": "field", "field": "source_file", "type": "path_str"},
                "--output",
                {"source": "output_file", "filename": "BOM导入模板.xlsx", "type": "path_str"},
            ],
        },
    },
}


def load_source_text(path: Path) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gbk"):
        try:
            return path.read_text(encoding=encoding)
        except Exception:
            continue
    return ""


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _const_str(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _default_output_name(script_path: Path, suffix: str = ".xlsx") -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", script_path.stem, flags=re.UNICODE).strip("_")
    stem = stem or "结果"
    return f"{stem}_结果{suffix}"


def _is_output_title(title: str) -> bool:
    normalized = title.replace(" ", "")
    return any(keyword in normalized for keyword in OUTPUT_KEYWORDS)


def analyze_dialog_calls(script_path: Path) -> list[dict[str, Any]]:
    source = load_source_text(script_path)
    if not source:
        return []

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    calls: list[dict[str, Any]] = []
    supported = {"askopenfilename", "askopenfilenames", "askdirectory", "asksaveasfilename"}

    class DialogVisitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> Any:
            name = _call_name(node.func)
            if name in supported:
                title = ""
                default_ext = ""
                initialfile = ""
                for keyword in node.keywords:
                    if keyword.arg == "title":
                        title = _const_str(keyword.value)
                    elif keyword.arg == "defaultextension":
                        default_ext = _const_str(keyword.value)
                    elif keyword.arg == "initialfile":
                        initialfile = _const_str(keyword.value)

                calls.append(
                    {
                        "dialog": name,
                        "title": title.strip(),
                        "default_ext": default_ext.strip(),
                        "initialfile": initialfile.strip(),
                        "lineno": getattr(node, "lineno", 0),
                        "col": getattr(node, "col_offset", 0),
                    }
                )
            self.generic_visit(node)

    DialogVisitor().visit(tree)
    calls.sort(key=lambda item: (int(item["lineno"]), int(item["col"])))
    return calls


def build_auto_dialog_adapter(relative_path: str, script_path: Path) -> dict[str, Any] | None:
    source = load_source_text(script_path)
    if any(pattern in source for pattern in HOST_GUI_PATTERNS):
        return None

    calls = analyze_dialog_calls(script_path)
    if not calls:
        return None

    fields: list[dict[str, Any]] = []
    sequence: list[dict[str, Any]] = []
    counters = {"file": 0, "files": 0, "directory": 0, "save": 0}

    for call in calls:
        dialog = str(call["dialog"])
        title = str(call["title"] or "").strip()

        if dialog == "askopenfilename":
            counters["file"] += 1
            field_name = f"input_file_{counters['file']}"
            fields.append(
                {
                    "name": field_name,
                    "kind": "file",
                    "label": title or f"输入文件 {counters['file']}",
                    "required": True,
                    "accept": "",
                }
            )
            sequence.append({"dialog": dialog, "source": "field", "field": field_name})
            continue

        if dialog == "askopenfilenames":
            counters["files"] += 1
            field_name = f"input_files_{counters['files']}"
            fields.append(
                {
                    "name": field_name,
                    "kind": "files",
                    "label": title or f"输入文件组 {counters['files']}",
                    "required": True,
                    "accept": "",
                }
            )
            sequence.append({"dialog": dialog, "source": "field", "field": field_name})
            continue

        if dialog == "askdirectory":
            counters["directory"] += 1
            if _is_output_title(title):
                sequence.append(
                    {
                        "dialog": dialog,
                        "source": "output_directory",
                        "field": "",
                    }
                )
                continue

            field_name = f"input_directory_{counters['directory']}"
            fields.append(
                {
                    "name": field_name,
                    "kind": "directory",
                    "label": title or f"输入文件夹 {counters['directory']}",
                    "required": True,
                    "accept": "",
                }
            )
            sequence.append({"dialog": dialog, "source": "field", "field": field_name})
            continue

        if dialog == "asksaveasfilename":
            counters["save"] += 1
            ext = str(call["default_ext"] or "").strip() or ".xlsx"
            initial_name = str(call["initialfile"] or "").strip()
            filename = initial_name or _default_output_name(script_path, suffix=ext)
            sequence.append(
                {
                    "dialog": dialog,
                    "source": "output_file",
                    "filename": filename,
                    "default_ext": ext,
                }
            )

    if not fields and not sequence:
        return None

    return {
        "kind": "dialog_auto",
        "mode_label": "网页运行",
        "summary": "通过脚本里的文件选择逻辑自动适配为网页表单。",
        "action_label": "上传并运行",
        "fields": fields,
        "runner": {
            "mode": "dialog_auto",
            "sequence": sequence,
        },
    }


def build_raw_adapter(script_path: Path) -> dict[str, Any]:
    return {
        "kind": "raw_host",
        "mode_label": "主机执行",
        "summary": "这个脚本没有明显的文件选择模式，当前以主机直接执行方式接入。",
        "action_label": "直接执行脚本",
        "fields": [
            {
                "name": "stdin_text",
                "kind": "text_multiline",
                "label": "标准输入（可选）",
                "required": False,
                "default": "",
                "placeholder": "如果脚本会调用 input()，可以把输入内容按行填在这里。",
            }
        ],
        "runner": {
            "mode": "raw_host",
        },
    }


def build_script_adapter(
    relative_path: str,
    script_path: Path,
    integrated_tool: dict[str, str] | None,
    support_only: bool,
    approved_kind: str | None = None,
) -> dict[str, Any]:
    if integrated_tool:
        adapter = {
            "kind": "existing_tool",
            "mode_label": "网页工具",
            "summary": "这个脚本已经有专门做好的网页工具页。",
            "action_label": "打开网页工具",
            "tool_id": integrated_tool["id"],
            "fields": [],
            "runner": {},
            "runnable": True,
        }
    elif support_only:
        adapter = {
            "kind": "support_only",
            "mode_label": "支持文件",
            "summary": "这个文件更适合作为其他脚本的依赖模块，不单独运行。",
            "action_label": "",
            "fields": [],
            "runner": {},
            "runnable": False,
        }
    elif relative_path in MANUAL_ADAPTERS:
        adapter = dict(MANUAL_ADAPTERS[relative_path])
        adapter["runnable"] = True
    else:
        auto_dialog = build_auto_dialog_adapter(relative_path, script_path)
        if auto_dialog:
            adapter = auto_dialog
            adapter["runnable"] = True
        else:
            adapter = build_raw_adapter(script_path)
            adapter["runnable"] = True

    actual_kind = str(adapter.get("kind") or "")
    if approved_kind is not None and actual_kind != approved_kind:
        raise ValueError(
            f"脚本适配类型与审核清单不一致: 期望 {approved_kind}，实际 {actual_kind}"
        )
    return adapter
