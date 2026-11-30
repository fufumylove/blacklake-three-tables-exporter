# 两人协作共同起点（2026-11-23）

## 起点与责任

- 仓库：`yingjiechen0510-ship-it/local-tools-portal`（私有）。
- 日常主分支：`main`。
- 首次协作固定标记：`collaboration-baseline-20261123`。此标记用于追溯，不随之后开发移动。
- Jack 主导需求、验收、合并和正式上线；同事在自己的电脑和任务分支上修改，完成后提交 PR。
- 本次只整理代码共同起点，不部署、不修改线上业务数据，不调整协作者或仓库权限。

## 本次核对结果

整理前本地 `main` 和实时获取的 `origin/main` 都是 `4fdc85395922f8913ba9114ffd23dd30e15f3460`，无分叉。本地另有尚未提交的已上线修改。

只读核验线上活动版本为 `20261123103459-1`，服务为 active。逐文件读取线上发布源码并比较 SHA-256，核对范围为发布清单的 1,162 个文件；不读取或复制业务数据库、用户上传、运行配置或密钥。

纳入共同起点的现有修改：

| 内容 | 主要文件 | 归入依据 |
| --- | --- | --- |
| 存储空间后台扫描、保存上次结果、页面轮询 | `portal_tools/admin_console/storage.py`、`storage_background.py`、`app.py`、存储页模板与脚本 | 与线上文件一致；见[发布记录](admin_storage_background_20261119.md) |
| 工资核算上传和匹配区域占整行 | `templates/salary_reconcile.html` | 与线上模板一致，只增加已有宽布局样式类 |
| 装车明细按可打印高度分页、固定一页宽、重复表头 | `processors/purchase_dispatch.py` | 与线上文件一致；见[发布记录](purchase_dispatch_pagination_20261123.md) |
| 对应回归检查 | `tests/test_baseline.py`、`tests/test_storage_background.py`、`tests/test_purchase_dispatch_pagination.py` | 与线上文件一致 |
| 最近一次发布的精确差异检查记录 | `deploy/reviewed_check_profile.json` | 从当前线上版本只读取回，替换本地旧发布记录 |

本次同步不改写上述功能。发布清单之外增加或更新的内容仅为协作说明和发布文档；原有 `.idea/` 文件属于已跟踪的编辑器元数据，不在服务器发布范围内。本次发现的工作区修改中，没有需要另存为未完成功能的代码。

`deploy/reviewed_check_profile.json` 只证明对应历史发布的检查范围，不是未来修改的通用通行证。下一次发布必须针对当时线上基线和实际差异重新生成、核验。

## 本次验证

- 存储后台扫描、存储监控、Office 转换与真实 PDF 分页：32 项通过。
- 管理页面渲染、存储接口权限和工资核算路由：3 项通过。
- 发布文件敏感信息、文档一致性及精确发布范围校验：41 项通过。
- `git diff --check`、本文相对链接和线上文件内容/权限比对通过。新增文档之外未修改业务逻辑；未重复执行全站回归。
- 页面检查首次启动被本机旧 Python 缓存文件读取阻塞，终止后改用独立缓存路径重跑通过；原应用源码和依赖版本未变。

## 从共同起点开始

新同事获得仓库权限后，在自己的电脑上执行：

```bash
git clone https://github.com/yingjiechen0510-ship-it/local-tools-portal.git
cd local-tools-portal
git switch -c codex/first-task collaboration-baseline-20261123
```

固定标记适合首次对齐。之后每个新任务都从最新主分支开始；先提交或妥善保留当前工作，保持工作区干净，再执行：

```bash
git switch main
git pull --ff-only origin main
git switch -c codex/your-task-name
```

分支名按任务更换。开发完成后推送自己的分支，并提交以 `main` 为目标的 PR，写明需求、改动范围、检查结果和未解决问题；页面调整附截图。由 Jack 审核、合并并安排上线。

代码仓库不包含正式业务数据或私人运行配置。新电脑需要另行安装开发依赖、建立独立测试运行目录和测试账号；克隆成功不代表已经完成开发环境配置。不要复制 Jack 的 `.runtime/` 或使用线上数据库进行开发测试。

## 共同阅读入口与开发边界

1. [当前状态](CURRENT_STATE.md)、[项目说明](../README.md)、[架构与模块职责](../PROJECT_CONTEXT.md)。旧日期章节为历史记录。
2. 根据任务找到 `portal_tools/`、`processors/`、对应 store、`templates/` 和 `static/` 中的所属模块。避免把新业务逻辑集中写进 `app.py`。
3. 涉及共享入口、权限、数据库结构或部署流程时先与 Jack 对齐；同一文件的并行修改需协调。
4. 仅检查本次改动和直接受影响功能。使用 `deploy/run_local_checks.py` 显式指定相关测试模块，避免触及真实运行数据；提交前执行 `git diff --check`。
5. 畅想复刻与同步已退役，历史数据保留；产品匹配仍由用户手动决定，不恢复自动匹配；工资临时任务按已有七天规则处理。
6. 当前说明是协作约定，不代表 GitHub 已启用强制审核或分支保护。账号授权、保护规则和新电脑环境属于后续准备工作。
