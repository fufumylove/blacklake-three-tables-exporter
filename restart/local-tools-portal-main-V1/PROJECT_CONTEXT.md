# 本地工具站项目上下文

更新时间：2026-07-11

这份文档用于让接手 `local-tools-portal` 的人或 Agent 快速建立可靠上下文。会变化的数量和验证结果统一放在 [`docs/CURRENT_STATE.md`](docs/CURRENT_STATE.md)；本文只描述稳定边界、owner 和工作方式。

## 先确认边界

- 正式项目 `/Users/jackchen/Documents/Playground/local-tools-portal` 的 tracked `main/origin/main` 是发布事实源。开始前先确认 HEAD、upstream 和 `git status --short`。
- `local-tools-portal_final_revise` 只是可选隔离 worktree。只有它基于当前正式 HEAD、已注册且工作树干净时才可作为沙箱；不能把陈旧或 dirty 副本回灌正式目录。
- `.runtime/` 是本机私有运行区，线上 `/var/lib/local-tools-portal/` 是真实持久运行区。两者都不能当代码目录覆盖。
- 普通开发任务不要先读敏感配置。只有连接服务器、部署、后台认证或外部服务排障确实需要时，才按需读取 `.runtime/agent_bootstrap.json` 和敏感配置，而且不得复述或写入文档、Memory、日志和测试。
- 默认浏览器页面要求登录。匿名白名单只包含登录、登出、首次管理员设置、健康检查、静态资源和产品资料库公开 PDF；机器接口另走 fail-closed 机器鉴权。

## 产品匹配使用边界（2026-09-14 用户明确要求）

产品匹配在对话框中由用户手动进行、选择和确认。不得接入 DeepSeek 或其他模型做后台产品匹配，不新增或启用视觉/向量索引、相似度评分、自动推荐、匹配 worker、批量匹配任务或同类自动化。普通的“优化工作台”“全部完成”“审查更新”不构成改变这条规则的授权。

现有产品资料库只作为资料来源，可按用户给定编号、名称或关键词检索、查看原图与记录，在对话中提供有来源的对照；不自动提交选品结论，不把候选素材的规格、MOQ 或价格从相似正式产品迁移过来。产品匹配 skill 的维护入口为 `/Users/jackchen/.codex/skills/trend-product-matcher/SKILL.md`。

## 项目定位

这是一个 Flask 公司内部工具平台，把 Excel、PDF、Word、AI、ERP、资料库、审批流和受控业务脚本封装成网页工具。

```text
浏览器
  -> Nginx :80/:443
  -> Gunicorn / wsgi.py
  -> app.py composition root
  -> catalog + portal_tools routes
  -> processors / services / stores / script runner
  -> runtime SQLite、上传、产物和任务状态
```

本地默认端口是 `8765`。线上典型布局：

```text
/opt/local-tools-portal       代码
/etc/local-tools-portal.env   受控环境变量
/var/lib/local-tools-portal   持久 runtime
local-tools-portal            systemd 服务
127.0.0.1:8765                Gunicorn 内部监听
```

公共访问地址只从 `PORTAL_PUBLIC_BASE_URL` 或当前部署配置读取，不在普通上手文档中硬编码。

## 推荐阅读顺序

1. `docs/CURRENT_STATE.md`、`README.md`、本文件。
2. `git status --short`、`git worktree list --porcelain` 和当前 upstream。
3. `catalog/official_tools.py`、`catalog/renderers.py`。
4. 目标功能在 `portal_tools/<feature>/`、`processors/`、`*_store.py`、`templates/`、`static/` 中的 owner。
5. `portal_settings.py`、目标测试和 `tests/route_snapshot.json`。
6. 仅查看 `app.py` 中的装配、全局 guard、兼容 wrapper 或尚未迁出的遗留 seam。
7. 共享脚本任务才读取 `script_manifest.py`、`script_catalog.py`、`script_adapters.py`、`script_runner.py` 和 `tool_library/`。
8. 只有云端任务才读取 `.runtime/agent_bootstrap.json`、当次必要的敏感配置和更新脚本。

## 代码职责

```text
app.py                         Flask composition root、全局 guard、兼容 glue 和少量遗留路由
wsgi.py                        Gunicorn 入口；导入时只初始化存储，worker hook 启动后台服务
portal_tools/app_bootstrap.py  存储初始化与 worker 生命周期边界
portal_settings.py             站点、代理、runtime、上传和外部集成环境变量
catalog/official_tools.py      正式工具目录事实源
catalog/renderers.py           工具页模板、view model 和 redirect 归属
processors/                    无状态或文件型业务处理
*_store.py                     SQLite 和持久化数据层
portal_tools/                  功能路由、service、view model、任务和集成 gateway
templates/                     Jinja 页面
static/                        共享 CSS/JS 与专用前端资产
script_manifest.py             共享脚本批准、哈希、依赖闭包和路径校验
script_catalog.py              从已批准脚本生成展示目录
script_adapters.py             网页表单到 callable/CLI 的显式适配
script_runner.py               从验证快照隔离运行并收集产物
tool_library/                  legacy/shared scripts、Manifest 注册表和种子资源
deploy/                        Gunicorn、systemd、Nginx、环境样例和发布辅助
```

`app.py` 不再是新功能默认 owner。新增正式工具先读 catalog 和现有 feature owner；业务处理放 `processors/` 或 service，持久化放 store，多路由功能放 `portal_tools/<feature>/`。

## 当前 owner map

| 领域 | 主要 owner |
| --- | --- |
| 正式工具目录/渲染 | `catalog/official_tools.py`, `catalog/renderers.py` |
| AI 外贸开发 | `portal_tools/ai_sales_development/`；`app.py` 只保留 runtime 路径、现有 AI 适配与 Blueprint 装配 |
| 财务 | `portal_tools/finance/routes.py`, `processors/` |
| 采购 | `portal_tools/purchase/`, `processors/purchase_*` |
| 质检与质量 AI | `portal_tools/quality/`, `processors/inspection_*`, `processors/translation.py` |
| 标签拆分 | `portal_tools/label_splitter/` |
| 工资核算 | `portal_tools/salary_reconcile/` |
| 产品资料库 | `portal_tools/product_library/`, `product_library_store.py` |
| 柬埔寨物料 ERP | `portal_tools/materials_erp/`, `materials_erp_store.py` |
| 畅想历史资料读取 | `portal_tools/q8_data/`；镜像复刻和同步已退役 |
| 包装审批 | `portal_tools/packaging_approval/`, `packaging_approval_store.py`；部分垂直流程仍在 `app.py` |
| 产品定义 Brainstorm | `portal_tools/design_brainstorm/`, `processors/design_brainstorm.py` |
| 管理后台 | `portal_tools/admin_console/` |
| 钉钉 | `portal_tools/dingtalk/` |
| Assistant 引导 | `portal_tools/assistant_guidance.py` |

## 工具与脚本接入

- 正式工具以 `catalog/official_tools.py` 为唯一目录来源；特殊页面和 redirect 在 `catalog/renderers.py`。
- 共享脚本不是自动信任目录。`tool_library/script_registry.json` 必须登记 `enabled`、SHA-256、适配器类型和显式依赖。
- Manifest 缺失、路径不规范、哈希变化、未声明依赖、依赖闭包异常或批准状态不一致时全部 fail closed。
- `existing_tool` 表示已由正式工具接管；`subsection: salary` 表示工资核算内部步骤，不应重复显示为独立入口。
- 新脚本不得依靠目录扫描自动获得 `raw_host` 执行入口。

## 认证与请求边界

- `before_request` 只做用户加载、登录和功能权限 guard，不执行建库、DDL 或启动调度器。
- 当前匿名浏览器端点：`static`、`health`、`login`、`logout`、`setup_admin`、`public_product_library_pdf`。
- 畅想镜像推送与同步已退役；历史资料读取继续执行原账号权限。
- 管理后台路径由运行配置生成，不写入普通文档。
- 用户密码、token、cookie、私钥、Webhook 和 API Key 永不进入代码、普通文档、测试或 Memory。

## Startup 与后台任务

- `portal_tools/app_bootstrap.py` 负责显式存储初始化；建库和迁移不得发生在请求链。
- `wsgi.py` 导入应用时初始化存储；Gunicorn `post_worker_init` 启动允许的 worker service。
- Checklist、翻译和包装提醒的耐久任务应有持久状态、跨进程锁/租约、失败终态、恢复路径和健康信号，不能只依赖 Web worker 内 daemon thread 的存活假设。
- `/health` 同时是存活/就绪证据；启用的关键 worker 不健康时应明确返回非就绪状态。

## Runtime 分区

本地默认 `.runtime/`，线上推荐 `/var/lib/local-tools-portal/`。主要分区：

- `auth/users.db`、`auth/analytics.db`、`auth/uploaded_files/`、`auth/generated_files/`
- `assistant_sessions/`、`sales_email_agent_sessions/`
- `ai_sales_development/`
- `purchase_inbound/`、`label_splitter/`、`label_split_jobs/`、`mark_tools/`
- `translation_jobs/`、`checklist_spec_jobs/`、`inspection_spot_report/`
- `salary_reconcile_jobs/`
- `materials_erp/`
- `product_library/`
- `packaging_approval/`
- `changxiang_mirror/`

`tool_library/data/` 只保存种子模板。修改前先判断目标是代码、种子、本地 runtime 还是线上 runtime；任何线上数据改动先备份。

## 本地验证

统一入口在导入应用前创建隔离 runtime，并关闭真实同步与通知：

```bash
.venv/bin/python deploy/run_local_checks.py tests.test_<相关模块> -v
# 仅检查修改过的 Python/JS/模板；无参数全量仅用于明确要求的全站检查。
git diff --check
```

路由快照必须在固定测试 `PORTAL_SECRET_KEY` 下生成，否则隐藏后台 endpoint 会漂移。

## 部署流程

1. 明确用户要求的是 GitHub push 还是线上部署；两者不是同一操作。
2. 确认正式 checkout、待发布文件和 runtime 排除范围；从现场只读线上基线建立独立候选，只叠加明确文件清单。
3. 保留完整基线源码清单、哈希及回滚版本，不修改运行中的不可变 release。
4. 按实际改动及直接依赖选择相关测试；路由变化才检查相关 route snapshot，共享脚本变化才检查 Manifest。相同候选证据复用，不在本地和服务器机械重复全量。详见 `docs/release_optimization.md`。
5. 使用 `.venv/bin/python deploy/update_from_runtime.py --candidate-root <绝对候选路径> --dry-run` 验证候选和线上基线；去掉 `--dry-run` 后发布，通过 `--status <发布编号>` 重连任务。只交付候选 `source/`，不交付 `.runtime/` 或候选证据目录。
6. 修改 Nginx 前先保留 80/443、ACME、证书路径和接口级限制，执行 `nginx -t` 后 reload。
7. 重启应用后验证服务健康和目标功能；鉴权改动再查登录/角色边界，服务器仅补充环境相关验证。
8. 畅想镜像复刻与同步已退役；保留历史数据库和独立读取，不恢复旧任务。

云端连接信息和命令只从当次 runtime 配置读取，不复制到本文。

## 文档治理

- 当前数量、commit、路由、测试和 owner 快照：`docs/CURRENT_STATE.md`。
- `tests/test_docs_consistency.py` 校验工具、脚本和路由数字，防止 README/快照继续漂移。
- `ARCHITECTURE_PLAN.md` 与 `docs/refactor_phase1_migration_report.md` 是历史账本，不能当当前事实源。
- `docs/frontend_asset_map.md` 记录桌面/移动页面族和截图基线。
- Memory 历史不直接重写；用 ad-hoc correction note 追加 verified canonical snapshot，并显式 supersede 旧数字。
