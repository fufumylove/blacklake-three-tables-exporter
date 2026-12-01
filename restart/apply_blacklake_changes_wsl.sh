#!/usr/bin/env bash
# Apply Blacklake three-table export changes to a fresh Jack/V1 clone in WSL.
# Run from Ubuntu after cloning the fixed baseline. Does NOT touch git.

set -euo pipefail

export REPO="${REPO:-$HOME/work/local-tools-portal}"
export BACKUP="${BACKUP:-/mnt/e/workbuddy/spaces/2026_11_25_16-46-41/backup/local-tools-portal-p0}"

python3 - <<'PY'
import hashlib
import os
from pathlib import Path

ROOT = Path(os.environ["REPO"])
BACKUP = Path(os.environ["BACKUP"])
SCRIPT_SHA = "34f9db23d9cc3942126fdc497c011eea8ddf08abbefdfd1e7192fd5b6f1f18b2"
SCRIPT_REL = "tool_library/scripts/小工单/黑湖三表导出.py"
TEST_REL = "tests/test_blacklake_process_export.py"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_new_file(rel: str) -> None:
    src = BACKUP / rel
    dst = ROOT / rel
    expected = sha256(src)
    if dst.exists():
        if sha256(dst) == expected:
            print(f"skip  {rel} (already correct)")
            return
        raise SystemExit(f"ERROR: {rel} exists with unexpected hash: {sha256(dst)}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    print(f"copy  {rel}")


def replace_once(path: Path, old: str, new: str, label: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new in text and old not in text:
        print(f"skip  {label} (already applied)")
        return
    if old not in text:
        raise SystemExit(f"ERROR: pattern not found for {label}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print(f"edit  {label}")


if not ROOT.is_dir():
    raise SystemExit(f"ERROR: repo not found: {ROOT}")

copy_new_file(SCRIPT_REL)
copy_new_file(TEST_REL)

if sha256(ROOT / SCRIPT_REL) != SCRIPT_SHA:
    raise SystemExit("ERROR: script sha256 does not match registry value")

adapter = '''    "小工单/黑湖三表导出.py": {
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
'''
replace_once(
    ROOT / "script_adapters.py",
    '    "请假精简明细.py": {\n',
    adapter + '    "请假精简明细.py": {\n',
    "script_adapters adapter entry",
)

registry_entry = '''    "小工单/黑湖三表导出.py": {
      "enabled": true,
      "sha256": "34f9db23d9cc3942126fdc497c011eea8ddf08abbefdfd1e7192fd5b6f1f18b2",
      "adapter_kind": "cli",
      "department": "data",
      "display_name": "黑湖小工单三表导出"
    },
'''
replace_once(
    ROOT / "tool_library/script_registry.json",
    '    "小工单/pythonProject/算工资/1.员工报表简化格式.py": {\n',
    registry_entry + '    "小工单/pythonProject/算工资/1.员工报表简化格式.py": {\n',
    "script_registry entry",
)

expected_entry = '            "小工单/黑湖三表导出.py": ("script-c26b94ee099a", "黑湖小工单三表导出", "cli"),\n'
replace_once(
    ROOT / "tests/test_script_manifest.py",
    '            "金蝶/pythonProject/订单更新详细核对.py": (\n'
    '                "script-458ef4bbda09",\n'
    '                "订单更新详细核对",\n'
    '                "cli",\n'
    '            ),\n'
    '        }\n',
    '            "金蝶/pythonProject/订单更新详细核对.py": (\n'
    '                "script-458ef4bbda09",\n'
    '                "订单更新详细核对",\n'
    '                "cli",\n'
    '            ),\n'
    + expected_entry
    + '        }\n',
    "test_script_manifest expected entry",
)

replace_once(
    ROOT / "docs/CURRENT_STATE.md",
    "| 获批共享脚本 | 16 | `tool_library/script_registry.json` 中 `enabled=true` |",
    "| 获批共享脚本 | 17 | `tool_library/script_registry.json` 中 `enabled=true` |",
    "CURRENT_STATE scripts count",
)
replace_once(
    ROOT / "docs/CURRENT_STATE.md",
    "| 独立脚本入口 | 10 | 获批脚本扣除 3 个 `existing_tool` 和 3 个 `salary` 内部步骤 |",
    "| 独立脚本入口 | 11 | 获批脚本扣除 3 个 `existing_tool` 和 3 个 `salary` 内部步骤 |",
    "CURRENT_STATE entry count",
)
replace_once(
    ROOT / "README.md",
    "16 个获批脚本，其中 10 个",
    "17 个获批脚本，其中 11 个",
    "README summary count",
)

print("DONE: Blacklake changes applied to", ROOT)
PY

echo "=== git status ==="
git -C "$REPO" status --short

echo "=== key checks ==="
cd "$REPO"
python3 -c "import hashlib,pathlib; print('script sha256', hashlib.sha256(pathlib.Path('tool_library/scripts/小工单/黑湖三表导出.py').read_bytes()).hexdigest())"
grep -n "| 获批共享脚本\|| 独立脚本入口\|| 路由快照 endpoint\|| Jinja 模板" docs/CURRENT_STATE.md
