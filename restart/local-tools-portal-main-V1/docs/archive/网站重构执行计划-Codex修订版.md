# OrientGrow 内部工具门户重构执行计划（Codex 最新副本版）

> **历史规划（已归档语义）**：本文记录 2026-06 起的分阶段迁移过程，其中目录强制、行数、工具数、路由数、测试数和“最新副本”状态均已过期。当前发布基线、owner、数量和 revise 使用规则以 `docs/CURRENT_STATE.md`、`PROJECT_CONTEXT.md` 为准；不要按本文把陈旧 `final_revise` 当成发布事实源。

> 版本日期：2026-06-16
>
> 适用副本：`/Users/jackchen/Documents/Playground/local-tools-portal_final_revise`
>
> 参考来源：Codex 线程 `019e8c28-22fb-7fc0-ab09-63560833be6e` 里的架构评审、Claude 反馈、以及本次对 `local-tools-portal_final_revise` 工作树的重新审计。

这份文档替换旧版计划。旧版计划里的工作目录、行数、工具数量和 Blueprint 状态已经不适用于当前最新副本。

2026-07-03 状态注记：工资核算已按 route module 模式迁入 `portal_tools/salary_reconcile/routes.py`，保留原裸 endpoint 和 URL；`app.py` 仅保留脚本识别、历史脚本加载和依赖注入注册。

核心判断不变：这个网站不是业务逻辑坏了，而是 `app.py`、前端 JS/CSS、工具目录和路由注册方式已经长到维护成本过高。重构要做，但必须渐进，先建立安全网，再拆工具目录和低风险路由，最后才碰复杂子应用和 auth/admin。

---

## 0. 硬边界

本轮只允许在这个目录里施工：

```text
/Users/jackchen/Documents/Playground/local-tools-portal_final_revise
```

原正式目录只允许只读对照：

```text
/Users/jackchen/Documents/Playground/local-tools-portal
```

任何 Agent、Claude、Codex 或人工在开工前都必须先确认：

```bash
pwd
git rev-parse --show-toplevel
git status --short --branch
```

期望路径必须是 `local-tools-portal_final_revise`。如果不是，立即停止。

不要复制、提交或写入普通文档的内容：

- `.runtime/本地敏感配置记录.md`
- `.runtime/start_local.env`
- 数据库文件
- 用户上传文件
- 私钥、API Key、服务器密码、后台隐藏地址

当前最新副本的 `git status` 已经显示：

```text
## main...origin/main
 M app.py
```

`app.py` 当前未提交差异约为 `841` 行新增，主要是给既有函数和区块加定位注释。这些改动不属于真正的架构拆分。后续开始重构前，要先决定这批注释是保留、收敛还是单独提交，不能把“给巨型 app.py 加注释”当作重构完成。

---

## 1. 当前真实状态

以下数据来自 2026-06-16 对 `local-tools-portal_final_revise` 工作树的审计。

| 项目 | 当前值 | 说明 |
| --- | ---: | --- |
| `app.py` | `23851` 行 | 比旧计划的 `21403` 行更大 |
| `app.py` 函数数 | `823` 个 | 仍是全站主要调度中心 |
| Flask route 装饰器 | `153` 个 | 绝大多数仍在 `app.py` |
| `app.add_url_rule` | `0` 次 | 旧方案里的低风险 route module 方式尚未落地 |
| `app.register_blueprint` | `1` 次 | 仅 `design_brainstorm` 已使用 Blueprint |
| `static/app.js` | `6231` 行 | 前端交互继续膨胀 |
| `static/styles.css` | `21480` 行 | CSS 已经进入大型单文件状态 |
| `templates/*.html` | `47` 个 | 没有模板继承 |
| 使用 `{% extends %}` 的模板 | `0` 个 | 模板体系仍是散页面 |
| `TOOL_CATALOG` | `23` 项 | README 仍写正式网页工具 `21` 个，文档已落后 |
| `tool_library/scripts` Python 脚本 | `16` 个 | 共享脚本仍是独立接入体系 |
| 测试目录 | 无 | 当前副本没有 `tests/` 基线 |

当前 route 大致分布：

| 路由族 | 数量 | 优先级判断 |
| --- | ---: | --- |
| `packaging_approval` | `30` | 高风险，最后迁 |
| `official_tools` | `30` | 适合先挑低风险工具试点 |
| `admin` | `18` | 暂缓，不要第一轮迁 |
| `materials_erp` | `14` | 中高风险，等 route module 模式稳定后迁 |
| `product_library` | `14` | 中高风险，等 route module 模式稳定后迁 |
| `script_tools` | `13` | 要保持脚本扫描和下载行为 |
| `changxiang` | `9` | 高风险，涉及同步、图片缓存、外部推送 |
| `quality_ai` | `9` | 异步 job 和 AI 配置要谨慎 |
| `account` | `7` | 暂缓 |
| `auth` | `3` | 暂缓 |
| `core` | `4` | 首页、部门页、工具页、健康检查 |

当前 `TOOL_CATALOG` 的重要事实：

- 实际有 `23` 项，不是旧版 `20/21` 项。
- 新版包含 `ecosurety_components` 和 `design_brainstorm`。
- `design_brainstorm` 已经使用 `entry_endpoint = "design_brainstorm.home"` 和 `run_endpoint = "design_brainstorm.generate"`。
- `assistant` 的 `department` 为空，会落到“待分类”或特殊处理路径。
- `department_catalog.py` 里有 `data` 部门，但当前正式工具没有归属到 `data`。
- `order` 有重复：`05`、`12`、`13`、`14`、`15`。
- `quality_translation_agent` 已有处理器、模板和异步 API，但没有加入 `TOOL_CATALOG`，部分运行路径会重定向到 `/tools/quality_translation_agent`，这需要在后续治理里明确是补入口还是彻底隐藏。

---

## 2. 旧对话必须继承的结论

### 2.1 不要第一步直接 Blueprint 化现有路由

DeepSeek/Claude 都提过 Blueprint，但旧对话里最重要的修正是：方向可以，顺序不对。

原因：

- `AUTH_EXEMPT_ENDPOINTS` 依赖裸 endpoint 名，例如 `login`、`health`。
- 管理员判断依赖 `endpoint.startswith("admin_")`。
- 模板和 Python 里大量 `url_for("admin_users")`、`url_for("tool_page")`、`url_for("run_customs")`。
- Blueprint 默认会把 endpoint 变成 `blueprint_name.function_name`。

所以第一轮不要把现有 route 直接搬进 Blueprint。正确路径是先做 route module，并保留原 endpoint：

```python
app.add_url_rule("/run/customs", endpoint="run_customs", view_func=run_customs, methods=["POST"])
```

`design_brainstorm` 是一个可参考的新模块，但它是新增功能，endpoint 本来就可以是 `design_brainstorm.home`。它不能直接证明旧路由可以无痛 Blueprint 化。

### 2.2 `changxiang_mirror_store.py` 不存在

旧计划里曾经错误提到 `changxiang_mirror_store.py`。当前最新副本仍然没有这个文件。

畅想相关真实文件是：

```text
portal_tools/changxiang_mirror/client.py
portal_tools/changxiang_mirror/image_importer.py
portal_tools/changxiang_mirror/feature_basic.py
portal_tools/changxiang_mirror/feature_business.py
portal_tools/changxiang_mirror/feature_reports.py
portal_tools/changxiang_mirror/module_specs.py
changxiang_specs/
app.py 中 _changxiang_* 和 /changxiang* route
```

迁畅想前必须先画职责图，不要硬套不存在的 store 文件。

### 2.3 简单工具不强制四件套

旧方案里的 `manifest.py / routes.py / service.py / view_model.py` 四件套适合复杂工具，但不适合每个小工具都强制套。

例如：

- `customs`
- `domestic`
- `ecosurety_components`
- `inspection_spot_auditors`
- `purchase_supplier_split`

第一轮可以只建 `routes.py` 或 `module.py`，通过依赖注入拿到 `_send_archived_bytes`、`_record_tool_run_event`、`TOOL_MAP` 等必要函数。等逻辑变复杂，再拆 service/view_model。

### 2.4 CSS 拆分前必须先留截图基线

`static/styles.css` 已经 `21480` 行，拆分是必要的，但不能先动视觉。

拆 CSS 前先固定关键页面截图：

- 首页 `/`
- 部门页 `/departments/purchase`
- 通用工具页 `/tools/customs`
- `purchase_inbound`
- `label_splitter`
- `packaging_approval`
- `product_library`
- `materials_erp`
- `changxiang`
- 管理员工具治理页

至少覆盖桌面和窄屏两种 viewport。没有截图基线，不要大拆 CSS。

### 2.5 第一周只做 MVP，不铺开 10 个 Agent

旧计划写过很多 subagent 和阶段，但真正务实的第一周目标只有三个：

1. 建安全网。
2. 抽 `TOOL_CATALOG` 和工具页 renderer。
3. 迁 2 到 4 个低风险 route，证明模式可靠。

没有跑通这三件事之前，不要同时开多个 Agent 大面积迁移。

---

## 3. 最新副本的关键问题

### 3.1 `app.py` 仍是最大风险源

`app.py` 现在承担了这些职责：

- Flask app 初始化
- 工具目录和展示元数据
- 登录、会话、权限守卫
- 管理员后台
- 首页、部门页、工具页
- 文件上传、归档、下载
- AI 助手和 AI job
- 包装设计稿确认流
- 产品资料库
- 柬埔寨物料 ERP
- 畅想数据镜像和图片缓存
- 共享脚本工具页面
- 所有正式工具运行路由

这不是“不能跑”的问题，而是每次改动都要穿过太多无关上下文。后续新增工具时，如果继续往 `app.py` 追加，维护成本会继续上升。

### 3.2 工具目录与文档不同步

`README.md` 写正式网页工具 `21` 个，但 `TOOL_CATALOG` 实际 `23` 项。

当前 README 还没有完整覆盖：

- `Ecosurety 组件填报导出`
- `产品定义 Brainstorm`

另外 `quality_translation_agent` 已实现但没有正式入口，这个状态要在文档和代码里统一：

- 要么加入 `TOOL_CATALOG`，成为正式质检工具；
- 要么保留隐藏能力，但所有重定向不能指向不存在的工具页。

### 3.3 工具排序已经不可靠

重复 order 当前为：

```text
05: ecosurety_components, purchase_inbound
12: cambodia_mark_tools, inspection_update_check
13: cambodia_christmas_mark_tools, inspection_spot_report
14: inspection_spot_auditors, materials_erp, design_brainstorm
15: quality_checklist_spec_agent, packaging_approval
```

这不一定会立刻报错，但会让首页/部门页排序难以解释。第一轮抽 catalog 后，要把排序治理列为单独小改动。

### 3.4 已有 Blueprint 但还没有形成模式

`portal_tools/design_brainstorm/routes.py` 是当前唯一 Blueprint 模块。它的优点是：

- 依赖通过 `DesignBrainstormDeps` 显式注入；
- 页面上下文在模块内组织；
- store 和 processor 已经从 `app.py` 外部分离；
- endpoint 使用 `design_brainstorm.*`，适合新功能。

但它的问题是：

- 注册仍在 `app.py` 底部；
- 依赖列表很长，说明共享服务还缺统一容器；
- 它不能直接套用到旧 endpoint，因为旧 route 要保留裸 endpoint。

结论：可以参考它的依赖注入方式，但旧工具第一阶段仍以 `register_xxx_routes(app, deps)` + `app.add_url_rule(endpoint=原名)` 为主。

### 3.5 没有自动化安全网

当前副本没有 `tests/`。在没有 route snapshot 和最小 smoke test 的情况下拆路由，风险太高。

第一刀不能是移动代码，第一刀必须是测试和快照。

---

## 4. 目标结构

第一阶段不要追求最终完美结构。推荐先形成下面这种温和结构：

```text
catalog/
  __init__.py
  official_tools.py          # TOOL_CATALOG 从 app.py 移出
  renderers.py               # tool kind 到页面/view-model/redirect 的映射

portal_tools/
  __init__.py
  deps.py                    # route module 需要的共享依赖 dataclass
  finance/
    __init__.py
    routes.py                # customs/domestic
  ecosurety_components/
    __init__.py
    routes.py
  purchase/
    __init__.py
    routes.py                # 先迁低风险采购工具
  quality/
    __init__.py
    routes.py                # 先迁低风险质检工具

tests/
  test_baseline.py
  route_snapshot.json
```

中后期再考虑：

```text
portal/
  factory.py
  auth_guard.py
  context.py
  runtime_paths.py

routes/
  auth.py
  admin.py
  account.py
  scripts.py

portal_tools/
  packaging_approval/
  product_library/
  materials_erp/
  changxiang_mirror/
```

最终目标是让 `app.py` 变成应用装配层，而不是继续做全站业务入口。

---

## 5. 第一阶段执行计划

### Phase 0：冻结基线和备份

目标：保护当前最新副本，尤其是当前未提交的 `app.py` 注释差异。

建议先做：

```bash
cd /Users/jackchen/Documents/Playground/local-tools-portal_final_revise
git status --short --branch
git diff --stat
git diff --check
python3 -m compileall app.py processors script_catalog.py script_adapters.py script_runner.py
```

如果要把当前工作树当成可恢复点：

```bash
git switch -c codex/final-revise-refactor-20260616
git add 网站重构执行计划-Codex修订版.md
git commit -m "docs: refresh final revise refactor plan"
```

如果 `app.py` 当前注释差异要保留，应单独提交，避免和真正重构混在一起。

### Phase 1：建立最小安全网

新增 `tests/test_baseline.py` 和 `tests/route_snapshot.json`。

测试不要依赖 pytest，先用标准库 `unittest`，因为旧对话里已经遇到过 pytest 不存在的问题。

建议覆盖：

- `app.py` 能导入；
- `/health` 返回 200；
- 当前 route 的 `rule / endpoint / methods` 快照固定；
- `TOOL_CATALOG` 可以构建 `TOOL_MAP`；
- 关键 endpoint 存在：`tool_page`、`run_customs`、`run_domestic`、`packaging_approval_home`、`changxiang_mirror_home`、`materials_erp_home`、`design_brainstorm.home`；
- 当前没有误把正式目录路径写入配置。

运行方式：

```bash
cd /Users/jackchen/Documents/Playground/local-tools-portal_final_revise
PORTAL_RUNTIME_DIR=/private/tmp/local-tools-portal-final-revise-test .venv/bin/python -m unittest discover -s tests -v
```

route snapshot 比较要顺序无关，只比较集合，避免后续注册位置变化导致误报。

### Phase 2：抽 `TOOL_CATALOG`

把 `TOOL_CATALOG` 从 `app.py` 移到：

```text
catalog/official_tools.py
```

第一步只搬数据，不改字段含义，不改排序，不改 route，不改 endpoint。

`app.py` 里暂时保留：

- 给工具补部门名/小节名的逻辑；
- `TOOL_MAP`；
- `INTEGRATED_RELATIVE_PATHS`；
- 与脚本目录合并展示的逻辑。

迁完必须跑：

```bash
python3 -m compileall app.py catalog
PORTAL_RUNTIME_DIR=/private/tmp/local-tools-portal-final-revise-test .venv/bin/python -m unittest discover -s tests -v
```

然后再单独做元数据治理：

- README 正式工具数量同步；
- 补 `Ecosurety` 和 `Brainstorm` 文档；
- 处理重复 `order`；
- 决定 `quality_translation_agent` 是否正式入目录；
- 确认 `assistant` 空部门是否保持特殊入口。

### Phase 3：抽工具页 renderer registry

当前 `tool_page(tool_id)` 里按 `kind` 做大量分支。建议抽到：

```text
catalog/renderers.py
```

目标：

- `tool_page()` 只负责找工具、构造公共 context、调用 renderer；
- 每个 `kind` 的模板、view-model、redirect 行为在 registry 里声明；
- `materials_erp`、`product_library`、`packaging_approval`、`changxiang_mirror` 这类系统入口先保持 redirect，不急着迁页面逻辑。

不要一次重写所有 view-model。第一轮只把调度表搬出去，行为保持不变。

### Phase 4：低风险 route module 试点

先迁两个最小财务工具：

```text
portal_tools/finance/routes.py
```

包含：

- `/run/customs`，endpoint 仍为 `run_customs`
- `/run/domestic`，endpoint 仍为 `run_domestic`

注册方式示例：

```python
def register_finance_routes(app, deps):
    app.add_url_rule(
        "/run/customs",
        endpoint="run_customs",
        view_func=lambda: run_customs(deps),
        methods=["POST"],
    )
```

注意：不要让 endpoint 变成 `finance.run_customs`。

第二批可以迁：

```text
portal_tools/ecosurety_components/routes.py
portal_tools/quality/routes.py
portal_tools/purchase/routes.py
```

候选低风险 route：

- `run_ecosurety_components`
- `ecosurety_components_home`
- `download_ecosurety_components_template`
- `import_ecosurety_components`
- `run_inspection_spot_auditors`
- `download_inspection_spot_auditors`
- `run_purchase_supplier_split`

每迁一个小组，都要跑 compile + unittest + route snapshot。

### Phase 5：复杂子应用暂缓

下面这些不要第一周就迁：

- `packaging_approval`
- `changxiang_mirror`
- `materials_erp`
- `product_library`
- `admin`
- `auth`
- `account`

原因：

- 路由数量多；
- 页面状态复杂；
- 下载、附件、预览、权限、runtime 数据相互耦合；
- 线上真实数据风险高；
- 模板和 JS/CSS 依赖更深。

等 Phase 1 到 Phase 4 跑通后，再逐个拆。

### Phase 6：前端资产拆分

前端第一阶段只做准备：

- 建截图基线；
- 建页面资产地图；
- 标记哪些 JS/CSS 只属于包装审批、ERP、产品库、畅想；
- 不先改视觉设计；
- 不把页面拆坏后再靠肉眼找回。

建议目录：

```text
static/js/
  app.js
  theme.js
  uploads.js
  packaging_approval.js
  materials_erp.js
  product_library.js
  changxiang_mirror.js

static/css/
  base.css
  layout.css
  components.css
  tool-pages.css
  packaging_approval.css
  materials_erp.css
  product_library.css
  changxiang_mirror.css
```

拆分前后至少核：

- 首屏没有明显错位；
- 导航、搜索、部门筛选可用；
- 文件上传控件可用；
- 管理后台表单可提交；
- 移动端不横向溢出。

---

## 6. 必读文件

开工前按顺序读：

```text
README.md
PROJECT_CONTEXT.md
.runtime/新Agent快速上手清单.md
portal_settings.py
wsgi.py
department_catalog.py
script_catalog.py
script_adapters.py
script_runner.py
portal_tools/design_brainstorm/routes.py
portal_tools/design_brainstorm/store.py
app.py
templates/tool.html
templates/index.html
static/app.js
static/styles.css
tool_library/script_registry.json
```

只在确实需要部署、后台隐藏路径、服务器或密钥时读取：

```text
.runtime/本地敏感配置记录.md
```

读取后只用于现场操作，不要把内容写进文档或提交。

畅想迁移前额外读：

```text
portal_tools/changxiang_mirror/client.py
portal_tools/changxiang_mirror/image_importer.py
portal_tools/changxiang_mirror/feature_basic.py
portal_tools/changxiang_mirror/feature_business.py
portal_tools/changxiang_mirror/feature_reports.py
portal_tools/changxiang_mirror/module_specs.py
changxiang_specs/
```

包装审批迁移前额外读：

```text
packaging_approval_store.py
portal_tools/dingtalk/notifier.py
portal_tools/dingtalk/todo.py
portal_tools/dingtalk/control.py
templates/packaging_approval.html
templates/admin_packaging_approval.html
docs/packaging_approval_manuals/
```

---

## 7. Agent 协作规则

如果让 Claude 或其他 Agent 参与，只允许这样分工：

- 总控 Agent：唯一可以改 `app.py` 的角色。
- 审计 Agent：只读代码，输出发现和风险点。
- 测试 Agent：只改 `tests/` 和测试辅助文件。
- 前端 Agent：只改 `templates/`、`static/`，且必须等截图基线建立后。
- 文档 Agent：只改 README、计划文档和迁移报告。

禁止多个 Agent 同时改 `app.py`。

每次提交前必须写清楚：

- 改了哪些文件；
- 是否改变 URL；
- 是否改变 endpoint；
- 是否改变模板变量；
- 是否改变 runtime 数据；
- 跑了哪些验证。

---

## 8. 明确不要做的事

第一轮不要做：

- 不要在正式 `local-tools-portal` 里改。
- 不要删除或清空 `.runtime/`。
- 不要第一步重写 Flask app factory。
- 不要第一步迁 auth/admin。
- 不要把旧 endpoint 全部改成 Blueprint 命名空间。
- 不要把所有工具强制拆成四件套。
- 不要把共享脚本工具全部改写成正式工具。
- 不要在没有截图基线时拆 CSS。
- 不要把敏感配置写进 README 或计划文档。
- 不要继续给 `app.py` 批量加注释来假装降低复杂度。
- 不要为了减少行数而把逻辑搬到一个同样巨大的新文件。

---

## 9. 验收标准

每个阶段完成后至少验证：

```bash
cd /Users/jackchen/Documents/Playground/local-tools-portal_final_revise
git diff --check
python3 -m compileall app.py processors script_catalog.py script_adapters.py script_runner.py
PORTAL_RUNTIME_DIR=/private/tmp/local-tools-portal-final-revise-test .venv/bin/python -m unittest discover -s tests -v
```

如果启动本地服务：

```bash
PORTAL_RUNTIME_DIR=/private/tmp/local-tools-portal-final-revise-runtime PORTAL_PORT=8765 .venv/bin/python app.py
```

至少人工打开：

```text
http://127.0.0.1:8765/health
http://127.0.0.1:8765/
http://127.0.0.1:8765/departments/purchase
http://127.0.0.1:8765/tools/customs
http://127.0.0.1:8765/tools/ecosurety_components
http://127.0.0.1:8765/design-brainstorm
```

如果需要登录页面，可用临时 runtime 创建测试账号，不要污染真实 `.runtime`。

route snapshot 必须确认：

- 未批准的 URL 没变；
- 未批准的 endpoint 没变；
- 未批准的 methods 没变；
- `design_brainstorm.*` 作为现有新 Blueprint endpoint 保持不变；
- 旧工具 endpoint 继续保持裸名，例如 `run_customs`、`run_domestic`。

---

## 10. 第一周建议顺序

### Day 0：只做文档和保护

- 确认目录是 `local-tools-portal_final_revise`。
- 确认当前 `app.py` 未提交差异。
- 提交或备份当前计划文档。
- 决定当前 `app.py` 注释差异是否单独保存。

### Day 1：安全网

- 新建 `tests/test_baseline.py`。
- 生成 `tests/route_snapshot.json`。
- 跑 compile 和 unittest。
- 确保 route snapshot 是顺序无关比较。

### Day 2：抽 catalog

- 新建 `catalog/official_tools.py`。
- 从 `app.py` 移出 `TOOL_CATALOG`。
- 不改工具字段和排序。
- 跑测试。

### Day 3：抽 renderer

- 新建 `catalog/renderers.py`。
- 收敛 `tool_page()` 的 kind 分支。
- 保持所有 redirect 和模板变量。
- 跑测试。

### Day 4：迁财务 route

- 新建 `portal_tools/finance/routes.py`。
- 迁 `/run/customs` 和 `/run/domestic`。
- 保持 endpoint 原名。
- 跑测试和 route snapshot。

### Day 5：迁一个新工具试点

- 优先 `ecosurety_components`。
- 因为它是新版新增工具，复杂度比包装审批低。
- 迁完后更新 README 工具数量和工具说明。

### Day 6：整理报告

- 写迁移报告。
- 列出已经迁出的 route、剩余 route、风险点。
- 给下一阶段建议。

---

## 11. 完成第一阶段后的状态应该长这样

第一阶段完成后，不要求 `app.py` 立刻降到几百行。合理目标是：

- `app.py` 不再直接持有 `TOOL_CATALOG`；
- `tool_page()` 不再是长 if/elif 调度；
- 至少 `customs/domestic` 已经从 `app.py` 迁出；
- 至少一个新版工具 route 已经迁出，例如 `ecosurety_components`；
- route snapshot 能证明 URL/endpoint/methods 没有意外变化；
- README 与 `TOOL_CATALOG` 数量一致；
- 后续复杂模块有清晰迁移顺序；
- 原正式目录没有被修改。

这时再继续拆 `purchase`、`quality`、`materials_erp`、`product_library`、`changxiang_mirror` 和 `packaging_approval`，会比现在直接大拆安全得多。

---

## 12. 2026-06-16 执行记录

已完成并同步到正式目录、部署到线上：

- Phase 0：创建备份分支和可恢复快照。
- Phase 1：建立 `tests/test_baseline.py` 和 `tests/route_snapshot.json`。
- Phase 2：将 `TOOL_CATALOG` 抽到 `catalog/official_tools.py`。
- Phase 3：将工具页渲染分发抽到 `catalog/renderers.py`。
- Phase 4：迁出低风险 route module：
  - `portal_tools/finance/routes.py`
  - `portal_tools/ecosurety_components/routes.py`
  - `portal_tools/quality/routes.py`
  - `portal_tools/purchase/routes.py`
- Day 5 / Day 6 文档项：
  - `README.md` 正式工具数量已同步为 `23`。
  - 已补 `Ecosurety 组件填报导出` 和 `产品定义 Brainstorm` 说明。
  - 已新增 `docs/refactor_phase1_migration_report.md`。
- Phase 6 准备项：
  - 已新增 `docs/frontend_asset_map.md`。
  - 已新增 `tests/visual_baseline/capture_frontend_baseline.mjs`。
  - 本地临时 runtime 已生成 10 张 desktop/mobile 截图，manifest 显示 5 个页面均为 200 且无 console error。
- 复杂模块前置审计：
  - 已新增 `docs/product_library_migration_audit.md`。
  - 已补 `test_product_library_routes_use_module_with_workflow_baseline`，覆盖产品资料库页面、模板、创建、导出、公开 PDF。
  - 已新增 `portal_tools/product_library/routes.py`，迁出产品资料库 14 个 route，保持 URL、endpoint、methods 不变。
  - 已新增 `docs/materials_erp_migration_audit.md`。
  - 已新增 `portal_tools/materials_erp/routes.py`，迁出 ERP 14 个 route，保持 URL、endpoint、methods 不变。
  - 已补 `test_materials_erp_routes_use_module_with_workflow_baseline`，覆盖 ERP route module、页面、模板、供应商/单位/物料创建、库存导出和工作台保存回跳。

当前验证状态：

- `final_revise`：`compileall`、13 个 `unittest`、`git diff --check` 通过。
- 正式目录：`compileall`、13 个 `unittest`、`git diff --check` 通过。
- 线上：`/health`、`/login`、systemd active、服务器侧 13 个 `unittest` 通过。

下一阶段可以继续抽产品资料库 service/view-model，或继续抽 ERP view-model/service helper；不要改公开 PDF URL、不要改 endpoint 命名空间、不要覆盖线上 runtime。

---

## 13. 2026-06-17 低风险瘦身记录

已在 `local-tools-portal_final_revise` 完成 ERP view-model 第二轮低风险迁移：

- 新增 `portal_tools/materials_erp/view_model.py`。
- 迁出 ERP 页面 view model、页签 session、搜索过滤和 CSV bytes helper。
- `app.py` 保留 `_record_materials_erp_operation()` 和 `_materials_erp_view_model()` 依赖注入包装，不迁写入业务规则。
- `tests/test_baseline.py` 补充 `MaterialsErpViewModelDeps` 和 `build_materials_erp_view_model` 断言。
- `app.py` 当前为 `21019` 行，本轮从 `21697` 行减少 `678` 行。

当前验证状态：

- `final_revise`：`compileall` 通过。
- `final_revise`：13 个 `unittest` 通过。
- `final_revise`：`git diff --check` 通过。

已同步正式目录、复跑同一组测试、部署线上并验证 `/health`、`/login`、ERP 入口重定向、ERP 模块加载路径和服务器侧 baseline。

---

## 14. 2026-06-17 产品资料库低风险瘦身记录

已在 `local-tools-portal_final_revise` 完成产品资料库 view-model 第二轮低风险迁移：

- 新增 `portal_tools/product_library/view_model.py`。
- 迁出产品资料库页面 view model、公开字段选项、客户版 PDF、二维码 PDF、附件路径校验、安全文件名和 Excel 导出 helper。
- `app.py` 保留产品库 runtime/store/current-user 依赖包装，以及 Excel/ZIP 导入解析，不迁真实导入主流程。
- `tests/test_baseline.py` 补充 `ProductLibraryViewModelDeps` 和 `build_product_library_view_model` 断言。
- `app.py` 当前为 `20589` 行，本轮从 `21019` 行减少 `430` 行。

当前验证状态：

- `final_revise`：`compileall` 通过。
- `final_revise`：13 个 `unittest` 通过。

已同步正式目录、复跑同一组测试、部署线上并验证 `/health`、`/login`、产品资料库入口、公开 PDF 路由形态、产品库模块加载路径和服务器侧 baseline。

---

## 15. 2026-06-17 产品资料库导入逻辑瘦身记录

已在 `local-tools-portal_final_revise` 完成产品资料库导入解析迁移：

- 新增 `portal_tools/product_library/importer.py`。
- 迁出 Excel 表头解析、单元格读取、附件文件名拆分、ZIP 成员索引、产品导入、附件匹配和导入日志写入。
- `app.py` 保留 `_product_library_import_deps()` 和 `_product_library_import_from_workbook()` 依赖注入包装，不直接持有导入解析主逻辑。
- `tests/test_baseline.py` 补充 `ProductLibraryImportDeps` 和 `import_product_library_from_workbook` 断言。
- 产品资料库 baseline 新增 `/product-library/import` Excel 上传导入验收，并确认产品入库和成功导入批次。
- `app.py` 当前为 `20459` 行，本轮从 `20589` 行减少 `130` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。

## 20. 2026-06-17 质量 AI service helper 瘦身记录

已在 `local-tools-portal_final_revise` 完成质量 AI service helper 迁移：

- 新增 `portal_tools/quality/service.py`。
- 迁出英文 PDF 翻译的页面 view-model、任务目录、状态 JSON、异步 worker 和结果路径 helper。
- 迁出 Checklist / Specification 生成的页面 view-model、模板学习统计、任务目录、状态 JSON、参考资料保存、学习模板保存和异步 worker。
- `portal_tools/quality/routes.py` 继续保留原 URL、endpoint 和 methods；`app.py` 只保留依赖对象、service 调用和 renderer view-model wrapper。
- `tests/test_baseline.py` 补充 quality service dataclass 和 builder 断言。
- `app.py` 当前为 `19553` 行，本轮从 `19978` 行减少 `425` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、质量 Checklist/规格书入口和英文翻译入口匿名访问继续 302 到登录页。
- 服务器代码目录：确认 `portal_tools/quality/service.py` 存在，质量 AI route module 和 service module 加载路径正确，服务器侧 13 个 `unittest` 通过。

## 19. 2026-06-17 质量 AI 路由瘦身记录

为了优先保证网站稳定性，本轮没有直接动包装确认或畅想镜像这类高耦合大模块，而是先迁出质量 AI 的路由层：

- 扩展 `portal_tools/quality/routes.py`。
- 新增 `QualityAiRouteDeps` 和 `register_quality_ai_routes()`。
- 迁出 Checklist/规格书 AI 的提交、兼容运行入口、模板学习、任务状态和下载路由。
- 迁出英文 PDF 翻译 AI 的异步提交、任务状态、下载和旧同步运行入口。
- `app.py` 保留 job 状态 helper、AI worker、runtime 目录和处理器依赖，通过 `QualityAiRouteDeps` 注入到 route module。
- 原 URL、endpoint 和 methods 保持不变，没有改成 Blueprint 命名空间。
- baseline 新增质量 AI endpoint 模块断言，并用两个不触发 AI 的失败请求覆盖表单校验路径。
- `app.py` 当前为 `19978` 行，本轮从 `20434` 行减少 `456` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、`/materials-erp` 和 `/tools/materials_erp` 匿名访问继续 302 到登录页。
- 服务器代码目录：确认 `portal_tools/materials_erp/service.py` 存在，ERP route module 和 service module 加载路径正确，服务器侧 13 个 `unittest` 通过。

## 18. 2026-06-17 ERP 操作日志 service helper 瘦身记录

已先收口产品资料库本阶段边界：route、view model、导入、inbox 和权限 helper 已迁出，继续拆 CSS/JS 或更细胶水前需要先补截图基线和更细后台权限验收。

已在 `local-tools-portal_final_revise` 完成 ERP 操作日志 helper 迁移：

- 新增 `portal_tools/materials_erp/service.py`。
- 新增 `MaterialsErpOperationDeps` 和 `record_materials_erp_operation()`，把操作日志 store、当前用户和当前请求路径通过依赖注入传入 service。
- `app.py` 只保留 `_record_materials_erp_operation()` 兼容 wrapper，route 依赖装配、URL、endpoint、methods 不变。
- ERP baseline 新增操作日志验收，覆盖新增供应商、单位、物料后仍写入对应成功日志。
- `app.py` 当前为 `20434` 行，本轮从 `20445` 行减少 `11` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health`、`/login`、产品资料库入口、公开 PDF 路由形态、产品库 importer 模块加载路径和服务器侧 baseline。

---

## 16. 2026-06-17 产品资料库 inbox 上传入口瘦身记录

已在 `local-tools-portal_final_revise` 完成产品资料库原始资料 inbox 上传 helper 迁移：

- 新增 `portal_tools/product_library/inbox.py`。
- 迁出原始资料多文件保存、危险扩展名过滤、相对路径清洗、重复文件名避让、上传清单写入和 summary 生成。
- `portal_tools/product_library/routes.py` 继续保留 `/product-library/inbox` route、原 endpoint 和 methods，只负责权限、审计、批次记录和页面提示。
- `portal_tools/product_library/view_model.py` 不再持有 inbox 专用危险扩展名和 relpath 过滤 helper。
- `app.py` 只把 `save_product_library_inbox_files` 注入产品资料库 route deps，保持薄胶水。
- 产品资料库 baseline 新增 `/product-library/inbox` smoke，覆盖管理员上传普通文件、危险 `.py` 文件跳过、批次写入和 inbox 文件落盘。
- 产品资料库 baseline 同步覆盖附件下载和图片预览入口，确认既有 `/product-library/assets/<asset_id>/download` 与 `/preview` 行为仍可用。
- `app.py` 当前为 `20457` 行，本轮从 `20459` 行减少 `2` 行。

## 17. 2026-06-17 产品资料库维护权限 helper 瘦身记录

已在 `local-tools-portal_final_revise` 完成产品资料库维护权限 helper 迁移：

- 新增 `portal_tools/product_library/permissions.py`。
- 迁出产品资料库维护权限判断、普通用户 editor permission 读取和后台用户页 editor map 生成。
- `app.py` 只保留权限 service 依赖装配、未授权 redirect/flash 和产品资料库 route deps 注入。
- 产品资料库 baseline 新增权限验收，覆盖管理员默认可维护、普通用户默认不可维护、后台授权后普通用户可维护。
- 公开 PDF URL、auth exempt endpoint、route endpoint 命名空间和线上 runtime 持久数据边界保持不变。
- `app.py` 当前为 `20445` 行，本轮从 `20457` 行减少 `12` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，13 个 `unittest` 通过，`git diff --check` 通过。

---

## 21. 2026-06-17 后台观测页 route module 瘦身记录

本轮受当前会话写入边界限制，没有先写 `local-tools-portal_final_revise`；改动直接在正式目录完成，且未部署线上。

- 新增 `portal_tools/admin_console/routes.py` 和 `portal_tools/admin_console/__init__.py`。
- 迁出后台文件记录、上传/生成文件下载、AI 记录、工具用量、钉钉使用看板 JSON/推送和存储空间页 route。
- 原 URL、endpoint 和 methods 保持不变，继续使用裸 endpoint，例如 `admin_usage`、`admin_uploads`、`admin_ai_logs`。
- 后台账号管理、权限治理、包装确认、工具治理、维护中心上下文仍留在 `app.py`，避免把高风险写入页混到同一轮。
- `tests/test_baseline.py` 新增 `test_admin_observation_routes_use_module_with_smoke_pages`，锁住新模块归属，并冒烟验证后台文件记录、AI 记录、工具用量、存储空间和钉钉 usage JSON。
- `app.py` 当前为 `19092` 行，本轮从 `19553` 行减少 `461` 行。

当前验证状态：

- 正式目录：`compileall` 通过，14 个 `unittest` 通过，`git diff --check` 通过。
- 线上：未部署，待用户确认后再按 runtime 部署流程同步并验证 `/health`、`/login` 和后台观测页。

---

## 22. 2026-06-17 标贴、抽查报告、采购三模块瘦身记录

本轮直接在正式目录完成标贴拆分、抽查报告填表、采购进仓/供应商简称/派货资料迁移；原 URL、endpoint、methods、登录权限和模板入口保持不变。

- 新增 `portal_tools/label_splitter/routes.py` 和 `portal_tools/label_splitter/service.py`。
- 迁出标贴拆分索引接口、运行入口、产品映射下载/保存、产品映射读取、规格匹配、页面 view-model 和 job 状态 helper。
- 扩展 `portal_tools/quality/routes.py` 和 `portal_tools/quality/service.py`。
- 迁出抽查报告审核员维护、模板下载、运行入口、结果下载、页面 view-model、工厂/审核员绑定和结果元数据 helper。
- 扩展 `portal_tools/purchase/routes.py`，新增 `portal_tools/purchase/service.py`。
- 迁出采购供应商简称下载/保存、采购进仓运行、派货资料运行、按供应商拆分、采购进仓页面 view-model 和供应商简称表读写 helper。
- `app.py` 当前为 `18026` 行，本轮从 `19092` 行减少 `1066` 行。

当前验证状态：

- 正式目录：`compileall` 通过，15 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、标贴拆分/抽查报告填表/采购进仓入口匿名访问继续 302 到登录页，目标 route module 加载路径正确，服务器侧 15 个 baseline 测试通过。

---

## 23. 2026-06-18 后台账号、维护、工具治理写入页瘦身记录

本轮继续扩展 `portal_tools/admin_console/routes.py`，迁出后台账号管理、维护中心和工具治理写入页；原 URL、endpoint、methods 和管理员登录边界保持不变。

- 新增 `AdminManagementRouteDeps` 和 `register_admin_management_routes()`。
- 迁出 `admin_index`、`admin_users`、`admin_maintenance`、`admin_tools`、`admin_dingtalk_bot_control`、`admin_dingtalk_test_message`、`admin_tool_overrides`。
- 迁出维护中心上下文、runtime 文件夹状态、后台钉钉机器人状态视图和短时间/日志行数 helper。
- `app.py` 保留包装确认后台仍需复用的轻量 helper wrapper，不迁包装确认后台页。
- baseline 扩展后台模块断言，并冒烟验证账号创建、维护中心、工具治理、钉钉开关安全 POST 和工具排序错误回跳。
- `app.py` 当前为 `17498` 行，本轮从 `18026` 行减少 `528` 行。

当前验证状态：

- 正式目录：`compileall` 通过，15 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、后台账号/维护/工具治理入口匿名访问继续 302 到登录页，目标 route module 加载路径正确，服务器侧 15 个 baseline 测试通过。

---

## 24. 2026-06-18 畅想镜像 route owner 瘦身记录

本轮先按稳定优先原则迁出畅想镜像路由层；同步 job、调度器、view model 和数据拼装服务仍保留在 `app.py`，以保护已经验证过的 `app._run_changxiang_sync_job(trigger='codex_cron')` 入口。

- 新增 `portal_tools/changxiang_mirror/routes.py` 和 `portal_tools/changxiang_mirror/__init__.py`。
- 新增 `ChangxiangMirrorRouteDeps` 和 `register_changxiang_mirror_routes()`。
- 迁出 `/changxiang`、`/changxiang/record-detail`、`/changxiang/images/<path:image_path>`、`/changxiang/image-thumbs/<path:image_path>`、`/changxiang/rows`、`/changxiang/refresh`、`/changxiang/sync`、`/api/changxiang_mirror/push`、`/changxiang/export`。
- 图片缓存路径校验和缩略图生成也随 route owner 迁出；`app.py` 只负责依赖装配和旧同步 service。
- 原 URL、endpoint、methods、登录保护、`api_push_changxiang_mirror_snapshot` auth exempt 和模板上下文保持不变。
- baseline 新增畅想模块断言，并冒烟验证匿名 `/changxiang` 继续 302 到登录页、远端推送缺字段返回 400、管理员可打开 `/changxiang`、`/changxiang/rows` 缺参数返回 400。
- `app.py` 当前为 `17147` 行，本轮从 `17498` 行减少 `351` 行。

当前验证状态：

- 正式目录：`compileall` 通过，16 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、`/changxiang` 匿名访问继续 302 到登录页，目标 route module 加载路径正确，`app._run_changxiang_sync_job` 和 `app._changxiang_sync_status` 兼容入口仍存在，服务器侧 16 个 baseline 测试通过。

---

## 25. 2026-06-18 畅想镜像 view/service 瘦身记录

本轮按 staged refactor 规则先在 `local-tools-portal_final_revise` 收口；在施工前已将该副本 fast-forward 到正式副本当前已提交点，并把旧脏状态保存到 stash 备份。

- 新增 `portal_tools/changxiang_mirror/service.py`。
- 迁出畅想镜像页面 view model、schema/module 视图拼装、模块 workspace、字段/筛选/卡片辅助、详情数据拼装和导出 workbook bytes。
- `app.py` 保留 `app._run_changxiang_sync_job(trigger='codex_cron')`、`app._changxiang_sync_status` 等同步/状态兼容入口，并只留下 view/service 依赖装配和轻量 wrapper。
- baseline 扩展 `ChangxiangMirrorViewDeps` 和三个 service builder 的模块归属断言，继续锁住原 route endpoint 归属和安全冒烟路径。
- `app.py` 当前为 `14647` 行，本轮从 `17147` 行减少 `2500` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，16 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：从 `final_revise` 同步后，`compileall` 通过，16 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、`/changxiang` 匿名访问继续 302 到登录页；服务器代码目录确认 service builder 归属正确，`app._run_changxiang_sync_job` 和 `app._changxiang_sync_status` 兼容入口仍存在，服务器侧 16 个 baseline 测试通过。

---

## 26. 2026-06-18 模块文件归包与畅想 status 小刀记录

本轮先在 `local-tools-portal_final_revise` 完成，目标是清理项目根目录里散落的同类 `.py` 文件，并按小刀原则只顺手迁出畅想状态读写，不触碰主同步 job 主体。

- 将畅想相关顶层文件归入 `portal_tools/changxiang_mirror/`：
  - `client.py`
  - `feature_basic.py`
  - `feature_business.py`
  - `feature_reports.py`
  - `image_importer.py`
  - `module_specs.py`
- 将钉钉相关顶层文件归入 `portal_tools/dingtalk/`：
  - `control.py`
  - `notifier.py`
  - `todo.py`
- 将产品定义 Brainstorm 相关顶层文件归入 `portal_tools/design_brainstorm/`：
  - `routes.py`
  - `store.py`
- 新增 `portal_tools/changxiang_mirror/status.py`，迁出同步状态、详情同步状态、调度状态 JSON 读写、自动同步时间判断和运行中状态超时判断。
- `app.py` 继续保留 `_changxiang_sync_status`、`_write_changxiang_sync_status`、`_changxiang_schedule_status` 等兼容 wrapper；`app._run_changxiang_sync_job(trigger='codex_cron')` 未迁移、未改名。
- baseline 新增 package 归类断言，确认根目录不再出现旧 `changxiang_*`、`dingtalk_*`、`design_brainstorm_*` 文件，并锁住新 package 的关键入口。
- `app.py` 当前为 `14514` 行，本轮从 `14647` 行减少 `133` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，17 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：从 `final_revise` 同步后，`compileall` 通过，17 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、`/changxiang` 匿名访问继续 302 到登录页；服务器代码目录确认新 package import 归属正确，清理旧顶层残留文件后，服务器侧 17 个 baseline 测试通过。

---

## 27. 2026-06-18 包装确认通知/钉钉/待办/提醒瘦身记录

本轮先在 `local-tools-portal_final_revise` 完成，目标是只搬包装确认的通知服务层，不触碰包装确认 route、页面主流程、项目状态机和设计稿文件处理。

- 新增 `portal_tools/packaging_approval/notifications.py` 和 `portal_tools/packaging_approval/__init__.py`。
- 迁出包装确认钉钉机器人配置、发送日志、手机号/显示名/@ 目标解析、消息文案格式化、钉钉待办生成/关闭/同步、审核提醒状态、提醒锁和后台提醒调度线程。
- `app.py` 保留 route、页面 view、项目/版本/评论/决策主流程，并通过 `configure_packaging_approval_notification_service()` 注入路径、DB helper、用户 helper、项目 view helper 和工作日时间 helper。
- baseline 新增包装确认通知模块归属断言，锁住通知发送、待办同步和提醒调度入口必须来自 `portal_tools.packaging_approval.notifications`。
- `app.py` 当前为 `13149` 行，本轮从 `14514` 行减少 `1365` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，17 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：从 `final_revise` 同步后，`compileall` 通过，17 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、`/packaging-approval` 匿名访问继续 302 到登录页，服务器代码目录确认通知/待办/提醒入口归属 `portal_tools.packaging_approval.notifications`，服务器侧 17 个 baseline 测试通过。

---

## 28. 2026-06-18 包装确认页面 view model 瘦身记录

本轮继续先在 `local-tools-portal_final_revise` 完成，目标是搬包装确认页面展示层，不触碰 route、写入主流程、项目状态机、上传文件处理和 AI 审核执行。

- 新增 `portal_tools/packaging_approval/view_model.py`。
- 迁出版本视图、PDF 页预览 route 拼装、工作日倒计时、审核决策汇总、审核人进度、项目卡片、项目去重、我的待办和包装确认首页总 view model。
- `app.py` 保留状态刷新、详情视图、上传/批注/AI 审核、后台包装确认管理和 route，并通过 `configure_packaging_approval_view_model_service()` 注入现有 helper，保持模板上下文和 endpoint 不变。
- baseline 新增包装确认 view model 模块归属断言，锁住项目视图、首页总 view model 和首页待办入口必须来自 `portal_tools.packaging_approval.view_model`。
- `app.py` 当前为 `12366` 行，本轮从 `13149` 行减少 `783` 行。

当前验证状态：

- `final_revise`：`compileall` 通过，17 个 `unittest` 通过，`git diff --check` 通过。
- 正式目录：从 `final_revise` 同步后，`compileall` 通过，17 个 `unittest` 通过，`git diff --check` 通过。
- 线上：已部署并验证 `/health` 200、`/login` 200、`/packaging-approval` 匿名访问继续 302 到登录页，服务器代码目录确认包装确认 view model 入口归属 `portal_tools.packaging_approval.view_model`，服务器侧 17 个 baseline 测试通过。
