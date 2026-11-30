# 新同事开发接入

## 当前接入状态（2026-11-23）

- 私有仓库：`yingjiechen0510-ship-it/local-tools-portal`；Jack 是仓库所有者。
- 共同起点：`collaboration-baseline-20261123`，详见[核对记录](collaboration_baseline_20261123.md)。日常开发使用更新后的 `main`。
- 已准备开发启动入口、任务模板、PR 模板和 Jack 的 `CODEOWNERS` 归属声明。
- Jack 升级 GitHub Pro 后，已通过在线接口启用并回读确认 `main` 分支保护：至少一位审核者批准、必须经代码负责人审核、新提交撤销旧批准、解决讨论、禁止强推和删除。`CODEOWNERS` 将所有文件归属 Jack，GitHub 校验无错误。
- 保留 Jack 的管理员例外，便于主导维护和处理自己的修改；普通协作者不能绕过审核。本项目未配置自动测试工作流，因此未虚设必过的在线测试名称；PR 必须提供相关检查证据。
- 同事：Kang Zhan，GitHub `fufumylove`，Windows。已接受邀请，在线回读确认 write 开发权限已生效；不授予管理或服务器权限。新电脑安装仍待本人完成。
- 本次已在 Jack 的 Mac 上通过 24 项启动隔离与敏感信息检查，并实测独立开发站的健康接口和首次管理员页面正常；检查结束后已停止测试服务。新电脑的安装、登录和业务转换仍须现场验收。

## 账号与权限

每个人使用自己的 GitHub 账号。同事先登录 `fufumylove`，在 GitHub 通知或邀请邮件中接受仓库邀请，再克隆仓库。不共享 Jack 的账号、令牌、服务器密钥或业务账号。

已生效规则：普通协作者向主分支交付必须经过 PR、至少一位审核者批准并要求代码负责人审核，后续新提交使旧批准失效，讨论须解决，禁止强推和删除。Jack 保留管理与发布权限。审核通过后 GitHub 的写权限仍允许协作者执行合并，团队约定由 Jack 最后操作；当前配置强制的是审核条件，不是只有 Jack 能点击合并。

## 支持的电脑环境

当前安装清单支持 Apple 芯片 Mac（arm64）和 Linux x86_64。

Windows x86_64 使用 WSL2 内的 Linux 环境，并把仓库放在 Linux 用户目录，例如 `~/work/local-tools-portal`。项目使用 `fcntl` 等 Unix 功能，不支持直接用原生 Windows Python 启动。Intel Mac、Windows ARM 等环境尚未纳入固定安装清单，需单独适配，不能直接套用下面的安装命令。

先准备 Git、可用的 GitHub 登录，以及 Python 3.11.8 或更高版本用于执行安装器。下面命令在 Mac 终端或 WSL Linux 终端中运行。安装器从仓库固定的发行清单下载 Python/Node 并验证哈希；不会更换系统默认 Python。

## Kang 的 Windows 准备步骤

以下操作在同事自己的电脑上完成。先在 Windows 设置中确认系统类型为 x64；ARM 电脑需另行适配。

在管理员 PowerShell 中查看可用发行版并安装 Ubuntu 24.04（名称以列表实际显示为准）：

```powershell
wsl --list --online
wsl --install -d Ubuntu-24.04
```

按提示重启，在开始菜单打开 Ubuntu，创建自己的 Linux 用户名和密码。已有 WSL 的电脑先用 `wsl --list --verbose` 核对发行版及 VERSION 为 2，避免重复安装。上述流程依据 [Microsoft WSL 安装说明](https://learn.microsoft.com/en-us/windows/wsl/install) 和[命令说明](https://learn.microsoft.com/en-us/windows/wsl/basic-commands)。

接下来所有安装与开发命令在 **Ubuntu 终端** 中运行：

```bash
uname -m
sudo apt update
sudo apt install -y git python3 gh ca-certificates
python3 --version
gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git
gh api user --jq .login
mkdir -p ~/work
cd ~/work
```

`uname -m` 应为 `x86_64`，Python 应满足前述最低版本；网页授权使用同事自己的账号，最后一行账号检查应显示 `fufumylove`。如果显示 Jack 或其他账号，先切回同事账号，不继续克隆。若授权网页未自动打开，按终端显示的地址与一次性验证码完成登录；不要发送验证码或访问令牌给别人。

接受邀请后，继续下方“首次安装”。仓库放在 `~/work`，不要把 Jack 的 Mac 虚拟环境复制过来，也不要在 Windows PowerShell 中运行 `.venv/bin/python`。启动后用 Windows 浏览器访问 `http://127.0.0.1:8876`。

## 首次安装

```bash
git clone https://github.com/yingjiechen0510-ship-it/local-tools-portal.git
cd local-tools-portal
python3 deploy/install_project_runtimes.py --prefix .runtime/runtimes --cache .runtime/runtime-downloads
```

使用项目 Python 创建独立依赖环境：

```bash
PORTAL_DEV_PYTHON_VERSION="$(cat .python-version)"
".runtime/runtimes/python-${PORTAL_DEV_PYTHON_VERSION}/bin/python3.11" -m venv .venv
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-tooling.txt
.venv/bin/python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-hashed.txt
.venv/bin/python -m pip check
```

若下载、版本或哈希检查失败，记录错误并交给 Jack，不去掉校验、不擅自升级依赖。安装锁定版本以 `.python-version`、`.node-version`、`requirements-hashed.txt` 为准。

## 启动自己的开发站

```bash
.venv/bin/python deploy/run_development.py
```

打开 `http://127.0.0.1:8876`，第一次创建自己的测试管理员。Ctrl+C 停止。端口被占用时使用 `--port 8877`。

该入口只监听本机，运行数据放在 `.runtime/development/`，单独生成并保留本地会话密钥；不继承终端里的工具站连接配置、AI 凭据或通知开关，默认关闭邮箱、钉钉和产品匹配 worker。重启后自己的测试账号及开发数据仍在。它不读取 `.runtime/agent_bootstrap.json`、私有配置记录或线上数据库。

仅用虚构或经允许的脱敏样例进行开发。不要复制 Jack 的 `.runtime/`，也不要把线上数据库放入开发目录。需要 AI、第三方系统或真实通知的任务，由 Jack 单独安排测试凭据与验证方式，不能直接移用生产配置。

普通页面与 Excel 任务可先从基础环境开始。涉及 Office 转 PDF 时，还需安装可启动的 LibreOffice，并运行 `.venv/bin/python deploy/office_pdf_preflight.py`；OCR 等其他功能按具体任务补齐系统依赖。新电脑安装和真实文件转换必须在那台电脑上验证，不能用 Jack 电脑的成功结果替代。

## 每个任务的工作方式

工作区干净时执行：

```bash
git switch main
git pull --ff-only origin main
git switch -c codex/your-task-name
```

一个分支只处理一个任务。优先阅读 `AGENTS.md` 和目标模块说明；同时修改公共文件时先协调。检查示例：

```bash
.venv/bin/python deploy/run_local_checks.py tests.test_development_launcher -v
git diff --check
```

把示例测试模块替换成自己功能对应的测试，不能只跑启动器测试就声称业务功能验证通过。

完成后提交明确的文件清单，推送任务分支，在 GitHub 打开 PR。按模板填写问题、范围、验证结果和未完成项；页面变化附前后截图。同事提交的 PR 由 Jack 审核当前版本。Jack 自己提交并推送的 PR 免自审。两种情况均由 Jack 决定何时上线。任务需求可使用仓库 Issues 中的“开发任务”模板。

Jack 要求合并或上线后，从可信的主分支工作副本运行以下命令。传入实际完成验证的完整提交 SHA。工具会核对 GitHub 登录账号、PR 作者、提交和推送记录，并检查讨论与检查结果。自己提交的更新自动使用已有的负责人例外；同事的更新只有在 Jack 批准当前提交后才走普通合并。正式部署沿用原发布流程。

```sh
python3 deploy/merge_release_pr.py <PR号> --head <已验证的完整提交SHA>
```

## 第一次接入验收

- 接受邀请，成功克隆私有仓库。
- 固定运行版本及依赖安装成功。
- 本地开发站启动，创建测试管理员并登录；重启后账号仍可使用。
- 完成分配功能的本地检查；需要转换工具时用脱敏样例验证转换结果。
- 推送一个任务分支，提交 PR，由 Jack 接收；同事不操作正式发布。

以上项目逐项在同事电脑上完成后，才算开发环境接入完成。
