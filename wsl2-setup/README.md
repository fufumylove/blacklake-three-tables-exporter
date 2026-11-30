# WSL2 安装与接入准备

## 我能直接代装吗？
不能在本会话里直接执行 WSL 安装：`wsl.exe` 与注册表查询被当前安全策略拦截，且 WSL 安装需要管理员权限与重启。系统预检已确认本机是 **Windows 11 专业版 build 22631**，满足 WSL2 条件；`Get-WindowsOptionalFeature` 因未提权无法读取状态。

## 已准备的两个脚本
1. `install_wsl2_admin.ps1`：在**管理员 PowerShell**中运行，安装 WSL2 + Ubuntu，并提示重启。
   > 本机 `wsl --list --online` 显示的有效名称是 **`Ubuntu`**，不是 `Ubuntu-24.04`；第一次运行若提示“无效的分发名称”，说明脚本已更新为正确名称，重新运行即可（无需重复执行流安装）。
2. `setup_ubuntu.sh`：重启并完成 Ubuntu 首次用户名/密码设置后，在 **Ubuntu 终端**运行；它会检查架构、安装基础工具、GitHub 登录、克隆 Jack 私有仓库、安装固定运行时与 `.venv` 依赖，并启动开发站。

## 使用步骤
1. 右键开始菜单 → “终端(管理员)” 或 “PowerShell(管理员)”。
2. 运行：
   ```powershell
   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
   & "E:\workbuddy\spaces\2026_11_25_16-46-41\wsl2-setup\install_wsl2_admin.ps1"
   ```
3. 按提示重启 Windows；Ubuntu 首次启动时创建 Linux 用户名和密码。
4. `wsl` 是 Windows 命令，请在 **Windows PowerShell（不必管理员）** 中确认 VERSION 为 2：
   ```powershell
   wsl --list --verbose
   ```
   > 在 Ubuntu 终端里运行 `wsl` 会提示 `command not found`，这是正常的；Ubuntu 内可用 `uname -a` 查看内核。
5. 在 Ubuntu 终端运行（注意 WSL 中 Windows 的 E: 盘路径是 `/mnt/e`）：
   ```bash
   bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/setup_ubuntu.sh
   ```
   注意：`gh auth login` 是交互式网页登录，请确保使用 `fufumylove` 账号并已接受 Jack 仓库邀请。
   - WSL 里若提示 `Failed opening a web browser ... executable file not found`，属正常现象：请在 **Windows 浏览器**手动打开 `https://github.com/login/device`，输入终端显示的 one-time code 并授权；保持 Ubuntu 终端窗口开启，`gh` 会自动继续。若超时或终端退出，重新运行 `gh auth login --hostname github.com --git-protocol https --web` 后重复手动授权。
   - `Authentication credentials saved in plain text` 是 gh CLI 的正常提示，令牌保存在您的 WSL 用户目录下，不要分享即可。
   - clone 若报 `HTTP/2 stream ... CANCEL` / `early EOF`，是网络层中断，不是权限问题。删除失败的 clone 目录后用 HTTP/1.1 重试：
     ```bash
     cd ~/work
     rm -rf local-tools-portal
     git -c http.version=HTTP/1.1 clone https://github.com/yingjiechen0510-ship-it/local-tools-portal.git
     ```
     仍失败可用 `--depth 1` 浅克隆应急，本次建分支/提交/PR 够用；后续需要完整历史再 `git fetch --unshallow`。`setup_ubuntu.sh` 已默认使用 HTTP/1.1。
6. 开发站启动后，在 Windows 浏览器打开 `http://127.0.0.1:8876`，创建测试管理员并验证重启后仍可登录。

## 迁移本次改动
开发站与测试管理员验收完成后，在 Ubuntu 运行迁移脚本（建分支、复制 7 个文件、逐文件核对 sha256、检查 registry 哈希；不提交、不 push）：
```bash
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/migrate_changes.sh
```
脚本要求：Jack 仓库 clone 工作树干净、origin 正确、备份目录存在；完成后 `git status --short` 应恰好 7 项变更。
   - 脚本只做 git/文件操作，与开发站是否运行无冲突；但必须在一个**空闲的 Ubuntu shell** 中执行。若当前终端还在跑 `run_development.py`（看不到 `$` 提示符），按 Ctrl+C 停止后再运行，或另开一个 Ubuntu 终端运行。迁移完成后如需网页验证，再重新启动开发站。

## 迁移后修正文档基线（重要）
如果迁移脚本执行时 `git pull` 更新了 main（本次从 `1768e4b` 到 `8900b38`），备份里的 `README.md` / `docs/CURRENT_STATE.md` 可能来自旧基线；先只重放本次计数改动：
```bash
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/fix_docs_after_pull.sh
```
该脚本把这两个文档恢复到当前 main，再只改 16→17、10→11；完成后仍应保持 7 项变更。

## WSL 复验
```bash
bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/verify_wsl.sh
```
它依次运行 `git diff --check`、CLI 11 项、manifest/docs、脚本 help、三个 `run_local_checks` 模块。任何失败请把完整输出贴回。
   - 若直接 unittest 阶段只有 `test_runner_executes_target_order_check_with_project_venv_dependencies` 返回 1（这是与目标订单核对脚本相关的既有用例，不影响本次脚本登记），继续运行 `verify_wsl_continue.sh`：它用项目规定的 `run_local_checks.py` 单独复验该用例，并完成其余检查。
     ```bash
     bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/verify_wsl_continue.sh
     ```
   - 若该 Target 用例在 `run_local_checks.py` 下仍失败，运行只读诊断脚本，打印 `result.json` 的 exception/stdout/stderr 与 pandas/site-packages 信息；不改项目源码：
     ```bash
     bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/diagnose_target_manifest.sh
     ```

## 完成后告诉我
复验完成后回来告诉我；我会给出提交与 PR 的精确命令清单，并继续交接准备。

## 注意
- 不要在原生 Windows PowerShell 中运行 `.venv/bin/python` 或启动门户。
- 不要把 Jack 的 `.runtime/`、真实业务样例、私有配置复制到仓库或 Git。
- 若出现 `wsl: 检测到 localhost 代理配置，但未镜像到 WSL`：这是 NAT 模式下 WSL 不能复用 Windows localhost 代理的警告，不是错误；clone/安装能成功就直接忽略。仅当 pip/安装器出现网络失败时，在 Ubuntu 执行 `env | grep -i proxy` 查看，并用 `unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy` 临时清除；不要先改全局 `.wslconfig` 网络模式。
- `install_project_runtimes.py` 下载 Python/Node 时**默认不打印进度**，只在全部完成后输出一行 JSON；若按 Enter 后看似“没反应”，先等几分钟。可在另一个 Ubuntu 终端检查：`ps -ef | grep [i]nstall_project_runtimes`、`du -sh .runtime/runtime-downloads .runtime/runtimes 2>/dev/null`、`ls -lh .runtime/runtime-downloads`；看到 `.part` 文件增长即正常。若确认卡死，Ctrl+C 后用 `python3 -u deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads` 重跑以显示更多输出。
- 若报 `http.client.RemoteDisconnected: Remote end closed connection without response`、`timeout` 或哈希不一致：先 `env | grep -i proxy` 检查代理；如代理无效则 `unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy` 后重试安装器。反复失败时用 `curl --retry` 预下载（仍会双重校验 sha256，不降低安全性）：
  ```bash
  cd ~/work/local-tools-portal
  bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/prefetch_runtimes.sh
  python3 deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads
  ```
- 中途退出后想确认是否已下载/安装完成，运行只读检查脚本：
  ```bash
  bash /mnt/e/workbuddy/spaces/2026_11_25_16-46-41/wsl2-setup/check_runtimes.sh
  ```
  它检查：Python/Node 可执行文件、`.portal-distribution.json` 收据、缓存 `.tar` 与 `.part`、缓存归档 sha256、`.venv/bin/python` 与 git 状态。只有可执行文件 + 收据 + 哈希都 OK 才算完成；只有 `.part` 说明下载中断，不算完成。`prefetch_runtimes.sh` 会自动续传已存在的 `.part`，无需手动删除。
- 任何安装/哈希失败，请记录错误交给 Jack，不要去掉 `--require-hashes` 或升级依赖。
