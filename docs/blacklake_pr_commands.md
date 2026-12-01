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

### 2026-11-30 实际执行结果
- 用户已在 WSL 原生终端执行 `git commit` 与 `git push -u origin codex/blacklake-process-export`。
- 实际 commit message：`新增黑湖工序、路线和绩效三表导出；进行权限隔离测试`（按用户现场确认）。
- 本地 HEAD：`9f55b6e5f31ddb0b90e1aec8a96c14f8c3aa7d92`。
- upstream：`origin/codex/blacklake-process-export`，`git rev-parse @{u}` 与本地 HEAD 一致。
- push 输出确认：`[new branch] codex/blacklake-process-export -> codex/blacklake-process-export`，并设置 tracking。
- 首次 `git ls-remote` 出现 GnuTLS/Windows schannel TLS 中断；这是网络/TLS 问题，不影响已成功的 push。用户在 WSL 中再次执行 `git -c http.version=HTTP/1.1 ls-remote --heads origin codex/blacklake-process-export` 仍报 `GnuTLS recv error (-110)`。该错误发生在 TLS 层，HTTP/1.1 配置不能解决；不要关闭 `sslVerify`，也不要重复 push。
- 远端 SHA 建议改用 GitHub CLI/API 或网页核对：
  ```bash
  gh api "repos/yingjiechen0510-ship-it/local-tools-portal/git/ref/heads/codex%2Fblacklake-process-export" --jq .object.sha
  ```
  或打开：`https://github.com/yingjiechen0510-ship-it/local-tools-portal/tree/codex/blacklake-process-export`
- 预期远端 SHA：`9f55b6e5f31ddb0b90e1aec8a96c14f8c3aa7d92`。
- 用户后续用 `gh api` 实测远端 SHA 与预期一致：`9f55b6e5f31ddb0b90e1aec8a96c14f8c3aa7d92`。
- 当前 PR：**PR #39「新增黑湖三表导出工具」**。用户已用 `gh pr view 39` 核对：
  - `state=OPEN`
  - `baseRefName=main`
  - `headRefName=codex/blacklake-process-export`
  - `changedFiles=7`
  - URL：`https://github.com/yingjiechen0510-ship-it/local-tools-portal/pull/39`
  - commits：`9f55b6e…`、`493cbda…`、`29a23d2…`
  - 不要重复创建 PR。
  - 完整闭环见 `docs/黑湖三表导出_缺陷修复与上线流程记录.md`。

## 4. 当前分支状态与两轮修复
```bash
git status --short --branch
git log --oneline -5
```

### 2026-12-01 文件名后缀修复（已提交并推送）
- 用户测试 `900843_1#条纹毛毯（绿）.xlsx` 与 `900843_2#条纹毛毯（棕）.xlsx` 时发现导出文件名丢失 `_1` / `_2`。
- 修复口径：产品号与产品名称优先从上传文件名 `#` 前/后解析；表格单元格兜底；`--allow-missing` 行为不变。
- 用户已完成 commit + push：
  - commit：`493cbda00c5215dd6d0dee7ddcc1bf9814ce856d`
  - message：`修复黑湖导出文件名丢失产品号后缀：优先从文件名解析产品号与名称`
  - 本地 HEAD 与 upstream 一致。
- 两份真实样例仅在临时目录只读验证，未入仓。

### 2026-12-01 空行中断修复（commit + push 已完成）
- 用户测试 `123#测试(1).xlsx` 时发现车工章节 R6 测试1 后有整行空行，导致输出只识别 1 个工序。
- 修复口径：工序名称为空的行直接跳过；只有序号、名称为空的行不生成工序；已有工序后遇到“名称有值但序号与工价都空”的行视为页脚并停止；严格模式缺工价仍报错。
- 合成测试已增至 28 项；三份真实样例仅在临时目录验证，未入仓。
- 当前脚本 SHA：`34f9db23d9cc3942126fdc497c011eea8ddf08abbefdfd1e7192fd5b6f1f18b2`。
- 当前 registry SHA：`3b81fb49e08639a2d39ec4a875b94f36e04a606273f6ed5d2b1bf846c901f390`。
- 用户已在 WSL 完成 commit：
  - commit：`29a23d2`（短 SHA）
  - message：`修复黑湖导出空行中断导致后续工序丢失：名称为空跳过、页脚停止`
  - 3 files changed, 44 insertions(+), 4 deletions(-)
- 随后 `git push origin codex/blacklake-process-export` 因 `GnuTLS recv error (-110)` 失败；改用 HTTP/1.1 与普通 push 重试后，进一步报 `Failed to connect to github.com port 443 after 133703 ms: Could not connect to server`。结论：当前是 WSL 到 GitHub 的网络/代理/DNS/IPv6 连接问题，不是代码或 commit 问题。不要重新 commit、不要 amend、不要 force push、不要关闭 `sslVerify`。
- 排查顺序：
  ```bash
  curl -4 -I --connect-timeout 15 https://github.com
  curl -6 -I --connect-timeout 15 https://github.com
  env | grep -i proxy
  getent hosts github.com
  ```
  若使用公司代理/VPN，先在 WSL 会话中配置对应的 `HTTP_PROXY` / `HTTPS_PROXY`，再重试 push。
- 用户先测试 `ssh -T git@github.com`：GitHub ED25519 主机指纹已确认并写入 known_hosts，最初返回 `Permission denied (publickey)`；后续配置 SSH key 后已返回 `Hi fufumylove! You've successfully authenticated, but GitHub does not provide shell access.`，说明 SSH 认证已可用。该提示是正常信息，`does not provide shell access` 不影响 Git push。
- 当前 HTTPS 443 仍可能不可达；改用 SSH push：
  ```bash
  cd ~/work/local-tools-portal
  git remote set-url origin git@github.com:yingjiechen0510-ship-it/local-tools-portal.git
  git remote -v
  git push origin codex/blacklake-process-export
  ```
  这只是修改本机 `.git/config` 的远端地址，不影响代码、commit、PR 或他人配置。
- 若需要恢复 HTTPS remote：
  ```bash
  git remote set-url origin https://github.com/yingjiechen0510-ship-it/local-tools-portal.git
  ```
- 用户已通过 SSH remote 成功 push：
  ```text
  493cbda..29a23d2  codex/blacklake-process-export -> codex/blacklake-process-export
  ```
- 用户已核对：
  ```text
  git rev-parse HEAD       = 29a23d2cbbd362c2fe0608a623abeb2b2842b454
  git rev-parse @{u}       = 29a23d2cbbd362c2fe0608a623abeb2b2842b454
  git ls-remote origin     = 29a23d2cbbd362c2fe0608a623abeb2b2842b454
  ```
- `git status --short --branch` 显示 `## codex/blacklake-process-export...origin/codex/blacklake-process-export`，无内容改动。PR #39 已创建并核对通过，详见 `docs/黑湖三表导出_缺陷修复与上线流程记录.md`。

## 5. 创建 PR（历史命令留档，PR #39 已创建）
由于 WSL 缺少 `xdg-open`，不要用 `--web`；使用 `--body-file`：
```bash
cat > /tmp/blacklake_pr_body.md <<'EOF'
新增黑湖三表导出工具；本分支追加两处修复：
1. 产品号与产品名称优先从上传文件名 # 前/后解析，修复 900843_1 / 900843_2 后缀丢失。
2. 工序章节内空行或仅序号行不再中断扫描，修复空行后工序丢失；页脚行仍忽略，严格缺价规则不变。
合成测试 28/28 通过，真实样例未入仓。
EOF

gh pr create \
  --base main \
  --head codex/blacklake-process-export \
  --title "新增黑湖三表导出工具" \
  --body-file /tmp/blacklake_pr_body.md
```

## 6. PR 描述（可复制）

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
