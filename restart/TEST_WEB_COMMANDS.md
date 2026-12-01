# 从新 clone 到测试网页上传验证：命令清单

> 目标：WSL 本地开发站 `http://127.0.0.1:8876`，在测试网页上传总文件并下载拆分后的 ZIP。
> 本清单用于测试验证；2026-11-30 已完成 commit + push，后续 PR 由用户在 WSL 另做；不修改 Jack 修复后的 `script_runner.py`。
> 以下命令按先后顺序执行；区分 Windows PowerShell、Ubuntu 终端、Windows 浏览器。

## A. Windows PowerShell（按需，WSL 已安装可跳过）

### A1. 检查 WSL2
```powershell
wsl --list --verbose
```
预期 Ubuntu 的 `VERSION` 为 2。

### A2. 如果未安装 WSL2 / Ubuntu
```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
& "E:\workbuddy\spaces\2026_11_25_16-46-41\wsl2-setup\install_wsl2_admin.ps1"
```
重启 Windows，Ubuntu 首次启动创建 Linux 用户名和密码。然后重新执行 A1 确认 VERSION=2。

### A3. 进入 Ubuntu
```powershell
wsl
```

---

## B. Ubuntu 终端 A：新 clone 与依赖

> 如果 `~/work/local-tools-portal` 已存在旧仓库，先改名保留，不要直接删除：
```bash
mv ~/work/local-tools-portal ~/work/local-tools-portal-old-$(date +%Y%m%d-%H%M%S)
```

### B1. GitHub 登录（如已登录可跳过）
```bash
gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git
gh api user --jq .login
```
最后一行必须是 `fufumylove`。若浏览器无法自动打开，在 Windows 浏览器打开 `https://github.com/login/device`，输入终端显示的一次性代码。

### B2. 从 Jack 修复后的基线重新 clone（带网络重试）
```bash
mkdir -p ~/work
cd ~/work

for i in 1 2 3 4 5; do
  echo "clone attempt $i"
  if git -c http.version=HTTP/1.1 clone https://github.com/yingjiechen0510-ship-it/local-tools-portal.git local-tools-portal; then
    echo "CLONE_OK"
    break
  fi
  if [ -d local-tools-portal ]; then
    mv local-tools-portal "local-tools-portal.failed-$i"
  fi
done

test -d ~/work/local-tools-portal/.git && echo "READY"
```
若连续 5 次仍失败，改用浅克隆（本次建分支/提交/PR 够用）：
```bash
cd ~/work
if [ -d local-tools-portal ]; then
  mv local-tools-portal "local-tools-portal.failed-shallow-$(date +%Y%m%d-%H%M%S)"
fi
git -c http.version=HTTP/1.1 clone --depth 1 https://github.com/yingjiechen0510-ship-it/local-tools-portal.git local-tools-portal
test -d ~/work/local-tools-portal/.git && echo "READY"
```
只有看到 `READY` 才能继续 B3 及后续命令。

### B3. 建任务分支
```bash
cd ~/work/local-tools-portal
git switch main
git pull --ff-only origin main
git switch -c codex/blacklake-process-export
```

### B4. 安装固定运行时与 venv（新 clone 必做）
```bash
cd ~/work/local-tools-portal
python3 deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads
P=$(cat .python-version)
".runtime/runtimes/python-${P}/bin/python3.11" -m venv .venv
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-tooling.txt
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-hashed.txt
.venv/bin/python -m pip check
```

#### 若运行时下载中断（Ctrl+C / RemoteDisconnected / timeout）

**检查点 1：诊断当前状态**
```bash
cd ~/work/local-tools-portal
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/check_runtimes.sh
```
看第 1/2 节可执行文件与收据、第 3/4 节缓存与哈希、第 5 节 venv。

**检查点 2：先复用旧 clone 缓存（不覆盖已有文件；不复制 `.part`）**
```bash
cd ~/work/local-tools-portal
mkdir -p .runtime/runtime-downloads
for d in ~/work/local-tools-portal-old-*; do
  [ -d "$d/.runtime/runtime-downloads" ] || continue
  cp -nv "$d"/.runtime/runtime-downloads/*.tar .runtime/runtime-downloads/ 2>/dev/null || true
done
```

**检查点 3：复核哈希**
```bash
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/check_runtimes.sh
```
第 4 节两份归档必须都是 `OK ... archive hash`。若仍是 `MISSING` / `BAD`，进入检查点 4。

**检查点 4：仅在上述检查不满足时续传下载**
```bash
cd ~/work/local-tools-portal
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/prefetch_runtimes.sh
```

**检查点 5：重跑安装器、venv、pip**
```bash
cd ~/work/local-tools-portal
python3 deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads
P=$(cat .python-version)
".runtime/runtimes/python-${P}/bin/python3.11" -m venv .venv
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-tooling.txt
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-hashed.txt
.venv/bin/python -m pip check
```

**检查点 6：最终确认**
```bash
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/check_runtimes.sh
```
成功标准：第 1/2/4/5 节无 `MISSING` / `BAD`，`pip check` 输出 `No broken requirements found.`

必须停下并贴出完整输出的情况：curl 重试 10 次后哈希仍不符；installer 持续 RemoteDisconnected / hash 不符；pip 依赖冲突；`git status` 出现非预期改动。

---

## C. Ubuntu 终端 A：应用黑湖 7 项改动并验证

### C1. 应用改动（幂等，不动 git）
```bash
cd ~/work/local-tools-portal
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/restart/apply_blacklake_changes_wsl.sh
```

### C2. 检查 7 项变更、哈希与计数
```bash
cd ~/work/local-tools-portal
git status --short
sha256sum tool_library/scripts/小工单/黑湖三表导出.py
grep -n "获批共享脚本\|独立脚本入口\|路由快照 endpoint\|Jinja 模板" docs/CURRENT_STATE.md
```
预期：
- `git status --short` 恰好 7 项；
- 脚本 sha256 为 `ee9f9741e725846b4aa125d742d398855fa4ac59e4cd31ba6ef4f85d75a20a33`；
- 计数为 `17 / 11 / 384 / 156`；
- `script_runner.py` 未被改动。

### C3. 单元与一致性测试
```bash
cd ~/work/local-tools-portal
.venv/bin/python -m unittest tests.test_blacklake_process_export -v
.venv/bin/python -m unittest tests.test_script_manifest tests.test_docs_consistency -v
```

### C4. 项目规定入口复验
```bash
cd ~/work/local-tools-portal
.venv/bin/python deploy/run_local_checks.py tests.test_blacklake_process_export -v
.venv/bin/python deploy/run_local_checks.py tests.test_script_manifest -v
.venv/bin/python deploy/run_local_checks.py tests.test_docs_consistency -v
```
重点：Jack 修复后，`test_runner_executes_target_order_check_with_project_venv_dependencies` 不应再因 `import csv` 失败。

### C5. CLI 与 diff 检查
```bash
cd ~/work/local-tools-portal
.venv/bin/python tool_library/scripts/小工单/黑湖三表导出.py --help
git diff --check
```

---

## D. Ubuntu 终端 A：生成脱敏/合成上传样例

> 不上传真实业务样例；样例放 `/tmp`，不进仓库。
```bash
mkdir -p /tmp/blacklake-upload
cd ~/work/local-tools-portal
.venv/bin/python - <<'PY'
from pathlib import Path
from openpyxl import Workbook

path = Path("/tmp/blacklake-upload/00123#测试包（红色）.xlsx")
wb = Workbook()
ws = wb.active
ws.title = "Sheet1"
ws["A1"] = "产品制造工序工价表"
ws["A4"] = "产品名称：测试包（红色）"
ws["D4"] = "产品号：00123"

sections = (
    ("A", 5, "一", "车工"),
    ("D", 5, "二", "手工"),
    ("D", 13, "三", "备料"),
    ("D", 19, "四", "包装"),
    ("D", 29, "五", "裁剪"),
)
for col, title_row, cn, key in sections:
    ws[f"{col}{title_row}"] = f"{cn}、{key}工序"
    price_col = "C" if col == "A" else "F"
    name_col = "B" if col == "A" else "E"
    seq_col = "A" if col == "A" else "D"
    ws[f"{price_col}{title_row}"] = "工价"
    for index, name in enumerate((f"{key}一", f"{key}二"), start=1):
        row = title_row + index
        ws[f"{seq_col}{row}"] = index
        ws[f"{name_col}{row}"] = name
        ws[f"{price_col}{row}"] = 0 if index == 1 else 0.12

wb.save(path)
print("created", path)
PY
```

---

## E. Ubuntu 终端 A：启动网站；Ubuntu 终端 B：健康检查

### E1. 终端 A 启动开发站（保持窗口运行）
```bash
cd ~/work/local-tools-portal
.venv/bin/python deploy/run_development.py
```
如 8876 被占用：
```bash
.venv/bin/python deploy/run_development.py --port 8877
```

### E2. 终端 B 健康检查
```bash
curl -fsS http://127.0.0.1:8876/health
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8876/login
```
若使用 8877，替换端口。

### E3. 交接文档要求的指定自动检查
```bash
cd ~/work/local-tools-portal
.venv/bin/python deploy/run_local_checks.py tests.test_baseline.PortalBaselineTest.test_health_endpoint tests.test_baseline.PortalBaselineTest.test_route_snapshot_matches tests.test_standard_tool_template tests.test_script_manifest tests.test_docs_consistency tests.test_blacklake_process_export -v
```

---

## F. Windows 浏览器：登录与上传验证

按顺序操作（无命令）：

1. 打开 `http://127.0.0.1:8876`（或 `http://127.0.0.1:8877`）。
2. 首次创建测试管理员并登录。
3. 终端 A 按 `Ctrl+C` 停止，重新执行 E1 启动命令，再次登录，确认账号与数据仍在。
4. 首页 → 数据分类 → 找到「黑湖小工单三表导出」卡片。
5. 上传 `/tmp/blacklake-upload/00123#测试包（红色）.xlsx`（WSL 路径；若浏览器文件选择器不便，可先把样例复制到 Windows 下载目录）。
6. 「需要生成的表」默认只勾选「工序表」；确认按钮显示「生成所选文件」。首次点击只下载一份 `1.工序-…xlsx`。
7. 再勾选「绩效表」后重新运行，下载 ZIP，确认 ZIP 内恰含 2 份文件；全选时为 3 份。
7. 用未登录窗口访问该工具入口，应跳转登录页。
8. 用无该工具权限的本地测试账号登录，应看不到入口或无法下载。
9. 用两个账号分别上传同名文件，确认不能下载对方结果。
10. 回归相邻「订单导入」：用脱敏订单样例上传并下载成功；没有脱敏样例则跳过并在记录中注明。

---

## G. Ubuntu 终端 B：下载 ZIP 核对

> 先把浏览器下载的 ZIP 放到可访问路径；下面以 Windows 下载目录为例。
```bash
ZIP=/mnt/c/Users/QCAdmin/Downloads/<实际下载文件名>.zip
OUT=$(mktemp -d)
unzip -q "$ZIP" -d "$OUT"
find "$OUT" -type f | sort
~/work/local-tools-portal/.venv/bin/python - "$OUT" <<'PY'
import sys
from pathlib import Path
from openpyxl import load_workbook

root = Path(sys.argv[1])
for path in sorted(root.rglob("*.xlsx")):
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    row2 = next(ws.iter_rows(min_row=2, max_row=2), [])
    print(path.name, "rows=", ws.max_row, "cols=", ws.max_column,
          "row2=", [cell.value for cell in row2][:8])
    wb.close()
PY
```
预期：
- 勾选数量决定下载数量：默认 1 份时直接下载单文件；勾选 2 份/3 份时 ZIP 内恰含对应数量的扁平 `.xlsx`；
- 文件名仍为 `1.工序-…xlsx`、`2.工艺路线-…xlsx`、`3.绩效-…xlsx` 的动态格式；
- 无输入表、无日志；
- 合成样例对应工序 11×8、路线 6×3、绩效 11×13；
- 产品号/产品名称为 `00123` / `测试包（红色）`，工价含 0 与 0.12。

---

## H. 后续动作与边界

```text
已完成：2026-11-30 显式暂存 7 个文件、commit、push 到 codex/blacklake-process-export
本轮不自动执行：gh pr create（后续由用户在 WSL 手动执行）
不上传：真实业务样例
不修改：script_runner.py、app.py、权限配置
暂不做：Jack 四文件 59/5/59 对照、黑湖实导
```
