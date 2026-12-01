# 基于 Jack 修复版 V1 重新开始：迁移说明

## 1. 新基线与原则
- 新包：`C:/Users/QCAdmin/Desktop/润植东来/local-tools-portal-main-V1/`（桌面原件未改动）。
- 工作区副本：`E:/workbuddy/spaces/2026_11_25_16-46-41/restart/local-tools-portal-main-V1/`。
- V1 无 `.git`，是修复后的 zip 快照；`script_runner.py:426-458` 已加入 stdlib 精确白名单，解决旧基线 `import csv` 失败问题。
- 旧 WSL 分支与 7 项改动：备份保留，废弃重来。
- 原则：**只复制 2 个新文件，5 个 Jack 新基线文件只做增量编辑**，禁止用旧备份整文件覆盖。

## 2. 已应用的 7 项改动
| 文件 | 处理方式 | 结果 |
| --- | --- | --- |
| `tool_library/scripts/小工单/黑湖三表导出.py` | 从备份复制 | sha256 `34f9db23…f5b6f1f18b2` |
| `tests/test_blacklake_process_export.py` | 从备份复制 | 28 项 CLI 测试（含缺章节、`--tables`、文件名产品号优先与空行跳过场景） |
| `script_adapters.py` | 增量插入黑湖 cli adapter | 含 `export_tables` 复选框，按钮「生成所选文件」，默认只选工序表 |
| `tool_library/script_registry.json` | 增量插入黑湖登记条目 | 17 条，display_name 黑湖小工单三表导出 |
| `tests/test_script_manifest.py` | expected 表新增一条 | 保留 V1 新增安全测试，script ID `script-c26b94ee099a` |
| `docs/CURRENT_STATE.md` | 16→17、10→11 | endpoint 384、模板 156 保持不变 |
| `README.md` | 16→17、10→11 | 同步摘要 |

`script_runner.py` 未被改动；工作区副本中 sha256 为 `2b3f228f28b0c4a7e6d5870143e9983c829fc2432a901889bf8f5c09f62f58ca`，与 V1 基线一致。

### 选择生成表（后续增量）
- 三份脚本均支持 `--tables process/route/performance`；CLI 未传时仍默认三表，网页默认只勾选工序表。
- adapter 增加 `export_tables` 复选框组，按钮为「生成所选文件」；脚本只生成选中文件，app.py 按结果数量直下或打 ZIP。
- 当前 WSL 仓库若已应用旧 7 项改动，运行增量脚本更新到本次口径：
  ```bash
  bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/restart/apply_select_tables_change_wsl.sh
  ```
  该脚本从备份复制完整文件，不重复插入 adapter，不改 `script_runner.py` / `app.py`，不执行 git 操作。

### 文件名产品号修复（2026-12-01）
- 产品号与产品名称优先从上传文件名的 `#` 前/后解析，表格单元格兜底；单元格产品号正则同时支持 `900843_1` 这类下划线后缀。
- 该修复解决 `900843_1#条纹毛毯（绿）.xlsx` / `900843_2#条纹毛毯（棕）.xlsx` 导出文件名丢失 `_1` / `_2` 的问题。
- 两份真实样例仅在临时目录验证，未入仓；仓库测试用合成 `00123_1` / `00123_2` 数据，测试数 27 项。完整闭环见 `docs/黑湖三表导出_缺陷修复与上线流程记录.md`。

### 空行中断修复（2026-12-01）
- 工序名称为空的行直接跳过，只有序号、名称为空的行不生成工序；已有工序后遇到“名称有值但序号与工价都空”的行视为页脚并停止。
- 修复 `123#测试(1).xlsx` 中 R6 测试1 后整行空行导致 R8/R9 工序丢失的问题；严格模式缺工价仍报错。
- 三份真实样例仅在临时目录验证，未入仓；仓库测试数增至 28 项。完整闭环见 `docs/黑湖三表导出_缺陷修复与上线流程记录.md`。

## 3. Windows 工作区验证结果
使用的解释器：`C:/Users/QCAdmin/AppData/Local/Programs/Python/Python313/python.exe`（系统 Python 3.13，含 openpyxl 3.1.5）。

| 检查 | 结果 |
| --- | --- |
| `py_compile script_adapters.py script_runner.py tool_library/scripts/小工单/黑湖三表导出.py` | 通过 |
| `python -m unittest tests.test_blacklake_process_export -v` | 11/11 通过 |
| `python tool_library/scripts/小工单/黑湖三表导出.py --help` | 正常；参数仅 `--input/--output-dir/--allow-missing` |
| `python -m unittest tests.test_script_manifest tests.test_docs_consistency -v` | 47 项中 5 项失败，均为 Windows 环境/基线问题，详见下节 |
| `docs/CURRENT_STATE.md` 计数 | 17 / 11 / 384 / 156，符合 V1 新基线 |

Windows 下 manifest/docs 的 5 项失败：
- 2 个 symlink 用例：原生 Windows 缺少创建符号链接权限；
- 2 个 script_runner 子进程用例：Windows 隔离/路径环境差异；
- 1 个 docs bootstrap 契约用例：`release_governance.authority` 基线契约问题。
这些不是本次 7 项改动引入；必须在 WSL 固定环境复验。

## 4. WSL 新流程（用户亲自执行）
1. 从 Jack 修复后的基线重新 clone（或切换到修复后的 main/分支），进入仓库：
   ```bash
   cd ~/work/local-tools-portal
   git status --short
   git switch main
   git pull --ff-only origin main
   git switch -c codex/blacklake-process-export
   ```
   若该分支已存在且要废弃旧分支，先与 Jack 确认后删除本地旧分支再建。
2. 应用迁移脚本：
   ```bash
   bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/restart/apply_blacklake_changes_wsl.sh
   ```
   脚本默认操作 `~/work/local-tools-portal`，备份源为 `/mnt/e/workbuddy/spaces/.../backup/local-tools-portal-p0`；可用 `REPO=... BACKUP=...` 覆盖。
3. 确认 git status 恰好 7 项变更，脚本 sha256 与 registry 一致。
4. 在 WSL 复验：
   ```bash
   .venv/bin/python -m unittest tests.test_blacklake_process_export -v
   .venv/bin/python -m unittest tests.test_script_manifest tests.test_docs_consistency -v
   .venv/bin/python deploy/run_local_checks.py tests.test_blacklake_process_export -v
   .venv/bin/python deploy/run_local_checks.py tests.test_script_manifest -v
   .venv/bin/python deploy/run_local_checks.py tests.test_docs_consistency -v
   .venv/bin/python tool_library/scripts/小工单/黑湖三表导出.py --help
   git diff --check
   ```
   重点确认 Jack 修复后：`test_runner_executes_target_order_check_with_project_venv_dependencies` 不再因 `import csv` 失败。
5. 提交与 PR：按 `docs/blacklake_pr_commands.md` 显式暂存 7 文件、commit、push、创建 PR；AI 不代提交/push/PR。

## 5. 仍待完成
- WSL 新 clone 完整复验；
- 网页上传/ZIP 对照、权限隔离、合成边界；
- Jack 四文件 59/5/59 与黑湖实导；
- PR 验收、合并、发布。

## 6. 边界
- 桌面 V1 原件未改动；旧备份与旧记录保留。
- 未覆盖 `script_runner.py` 修复和 V1 新增安全测试。
- 不包含真实业务样例、账号凭据或私有配置。
