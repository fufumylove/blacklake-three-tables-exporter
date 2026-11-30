# 当前 PR 提交与描述清单（在 WSL 亲自执行）

> 本文件是工作区内部清单，不进入仓库。AI 不代提交、不 push、不创建 PR。

## 1. 提交前复核
```bash
cd ~/work/local-tools-portal
git status --short
git diff --check
```
预期只看到 7 个目标文件的变更。若出现额外的 mode change（如 `100755→100644`）或 `.runtime`、测试产物，先不要暂存它们。

## 2. 只暂存 7 个文件（不要用 git add -A / git add .）
```bash
git add tool_library/scripts/小工单/黑湖三表导出.py \
  tests/test_blacklake_process_export.py \
  script_adapters.py \
  tool_library/script_registry.json \
  tests/test_script_manifest.py \
  docs/CURRENT_STATE.md \
  README.md

git diff --cached --stat
git diff --cached --check
```
`--stat` 必须只显示上述 7 个文件；若有 mode change 或其他路径，执行 `git restore --staged <path>` 取消暂存。

## 3. 提交与推送
```bash
git commit -m "在数据分类新增黑湖工序、路线和绩效三表导出"
git push -u origin codex/blacklake-process-export
```
核对本地/远端 HEAD 一致：
```bash
git rev-parse HEAD
git ls-remote origin refs/heads/codex/blacklake-process-export
```

## 4. 创建 PR
```bash
gh pr create --base main --head codex/blacklake-process-export \
  --title "在数据分类新增黑湖工序、路线和绩效三表导出" --web
```

## 5. PR 描述（可复制）

### 要解决的问题
在数据分类新增「黑湖小工单三表导出」共享脚本工具：上传一份工价表总文件，可选择生成工序表、工艺路线表、绩效表；网页默认只勾选工序表，单选直接下载，多选打包 ZIP。产品号/产品名称/工价按总文件提取；8/3/13 列规则已由 Jack 确认。

### 修改范围
- 新增 `tool_library/scripts/小工单/黑湖三表导出.py`：cli 脚本，支持 `--input`、`--output-dir`、`--allow-missing`、`--tables process/route/performance`；CLI 未传 `--tables` 仍默认三表，网页默认只生成工序表。
- 新增 `tests/test_blacklake_process_export.py`：22 项 CLI 级 unittest，含缺章节、产品编号标签、零章节与选择生成场景。
- `script_adapters.py`：新增 cli 适配器与 `export_tables` 复选框组，按钮「生成所选文件」；runner 传 `--input`、`--output-dir`、`--tables`；不暴露宽松模式。
- `tool_library/script_registry.json`：登记 `小工单/黑湖三表导出.py`，display_name 为「黑湖小工单三表导出」。
- `tests/test_script_manifest.py`：更新批准脚本 ID/名称/类型期望表。
- `docs/CURRENT_STATE.md`、`README.md`：获批共享脚本 16→17，独立脚本入口 10→11。

### 验证结果
- 开发站启动、Windows 浏览器创建测试管理员、Ctrl+C 停止后重启仍可登录。
- CLI 22/22 通过；docs consistency 17/17 通过。
- 在 Jack 修复版新基线上，Target runner 用例不再因 `import csv` 失败；manifest 相关测试需按最终 WSL 环境复验结果填写。
- 脚本 `--help` 正常；`git diff --check` 通过；`--tables` 单选/多选/非法值与空选均按预期返回。

### 未验证/需要 Jack 确认
- `test_runner_executes_target_order_check_with_project_venv_dependencies` 在本机失败：项目内置 Python 运行时的 stdlib 目录被 `script_runner.verified_python_environment()` 过滤，导致 `Target订单核对.py` 的 `import csv` 抛 `ModuleNotFoundError`。这是基线既有问题，与本次 7 个文件改动无关。按协作规则本 PR 不修改公共入口，后续另开任务并先与 Jack 对齐。
- 黑湖实导待验：本地导出与样例一致，尚未在黑湖测试环境用未占用产品号做端到端导入。

### 交接
- [ ] 已同步最新 main，处理本次任务相关冲突。
- [ ] 未提交运行数据、真实业务文件、账号凭据或私有配置。
- [ ] 已执行与改动有关的检查和 `git diff --check`。
- [ ] 请 Jack 验收、决定合并并安排上线。
