# 阿拉秀智能工作台 — 架构改进方案（修订版）

> **历史文档。** 下列数字和阶段计划是 2026-06-03 的审计快照，不能代表当前实现，也不能作为发布基线。当前工具数、脚本数、路由数、测试数、owner 和鉴权边界请以 [`docs/CURRENT_STATE.md`](docs/CURRENT_STATE.md) 及代码一致性测试为准。
>
> 其中“0 个测试”“20 个正式工具”“20,178 行 `app.py`”等结论已被后续迁移取代；本文只保留为架构演进账本。

> 基于 2026-06-03 完整代码审查，综合 Codex 审阅意见修订。
> 核心原则：渐进式、可回退、不影响线上、先基线和安全网再搬结构。

---

## 一、现状实测数据

| 指标 | 实测 | 判断 |
| --- | ---: | --- |
| `app.py` 行数 | 20,178 | 严重超标 |
| `app.py` route decorators | 139 | 全部注册在顶层 app 对象上 |
| `TOOL_CATALOG` 行数 | ~725 | 纯声明式数据，不应占用 app.py |
| `static/app.js` 行数 | 5,027 | 单文件，无模块拆分 |
| `processors/*.py` | 16 个文件，共约 9,101 行 | 粒度合理 |
| `*_store.py` | 6 个主要 store，共约 4,595 行 | 职责相对清晰 |
| 共享脚本 `.py` | 16 个 | 目录结构随意 |
| 自动化测试 | 0 | 无任何测试 |
| 正式工具数 | 20 | 三种接入模式并存 |

### 主要路由族

| 路由族 | 约数 | 说明 |
| --- | ---: | --- |
| `/packaging-approval` | 30 | 最大且最复杂，多角色多状态 |
| `/run` | 21 | 正式工具运行入口 |
| `/product-library` | 12 | 产品资料库 |
| `/script-tools` | 11 | 脚本工具 + 工资核算扩展 |
| 动态管理员后台路径 | 11 | 依赖 `ADMIN_CONSOLE_PATH` |
| `/erp/materials-erp` | 9 | ERP 写入接口 |
| `/changxiang` | 8 | 畅想镜像 |
| `/api/quality` | 7 | Checklist / 翻译异步 job |
| `/account` | 6 | 个人历史、收藏、下载 |
| `/tools` | 6 | 正式工具页和下载 |
| `/materials-erp` | 5 | ERP 页面、模板、导出 |

---

## 二、问题根因

`app.py` 不是没有拆分意识——`processors/` 和 `*_store.py` 已经证明有拆分基础。问题是路由层、view model 层、feature service 层和 app setup 层仍然耦合在同一个文件里。它同时承担：

- Flask app 创建、配置、ProxyFix、secret、upload 限制
- runtime 路径和所有 runtime 子目录常量
- `TOOL_CATALOG`、`TOOL_MAP`、`INTEGRATED_RELATIVE_PATHS`
- 全局 `before_request` 权限守卫和 `context_processor`
- 上传归档、生成文件归档、审计记录、下载响应
- 首页、部门页、工具页、脚本工具页的 view model
- 正式工具运行入口、脚本工具运行入口
- 包装设计稿确认（评论、圈点、PDF 预览、AI review、钉钉通知）
- 产品资料库（附件、公共 PDF、二维码、导入）
- 畅想镜像（结构、数据、图片缓存、同步调度）
- 柬埔寨物料 ERP 页面和写入接口
- 工资核算多步骤网页流程
- Checklist / Specification 与翻译异步 job

---

## 三、修改方案（八批次渐进）

### 阶段 0：基线和安全网（必须先做）

任何代码移动前，先建立可验证的基线。

#### 0.1 生成当前架构基线

```bash
# 路由 + endpoint 快照
python3 - <<'PY'
from app import app
for rule in sorted(app.url_map.iter_rules(), key=lambda r: (str(r.rule), r.endpoint)):
    print(rule.endpoint, sorted(rule.methods), rule.rule)
PY

# url_for 引用清单
rg -n "url_for\\(" app.py templates

# 权限豁免和 endpoint 判断
rg -n "request\\.endpoint|AUTH_EXEMPT_ENDPOINTS|endpoint\\.startswith" app.py

# 前端页面依赖
rg -n "data-proof|data-label|data-salary|data-material|data-changxiang|data-script" static/app.js templates
```

> 注意：导入 `app` 可能会初始化 runtime 或调度逻辑，只在本地工作区跑。不要提交敏感数据。

#### 0.2 补最小 smoke tests

优先覆盖"站点不会被架构移动搞挂"：

1. `GET /health` 返回 200
2. 未登录访问 `/login` 返回页面
3. 无用户时 setup admin 页面行为 / 有用户时 login 页面行为
4. 登录后访问首页 `/`
5. 登录后访问一个正式工具页 `/tools/customs`
6. 登录后访问一个脚本工具页 `/script-tools/<script_id>`
7. 静态资源 `static/app.js` 和 `static/styles.css` 返回 200

```python
# tests/test_smoke.py
import pytest
from app import app as flask_app

@pytest.fixture
def client():
    flask_app.config["TESTING"] = True
    with flask_app.test_client() as client:
        yield client

def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json["ok"] is True

def test_login_page(client):
    response = client.get("/login")
    assert response.status_code == 200
```

用 pytest + Flask test client，在本地 `.venv` 里跑。

#### 0.3 本地验证基线

```bash
python3 -m compileall app.py processors script_catalog.py script_adapters.py script_runner.py
curl http://127.0.0.1:8765/health
```

如果端口已被占用，先用 `管理内网工具站.sh status` 查，不要随便杀未知进程。

---

### 阶段 1：低风险瘦身（第一批代码改动）

这一阶段只移动数据声明和纯函数，不碰路由注册方式。

#### 1.1 提取 `tool_catalog.py`

把 app.py 中约 725 行的 `TOOL_CATALOG` 列表移到新文件。

```text
tool_catalog.py   # 新建，放在项目根目录
```

注意点：
- `TOOL_CATALOG` 中引用了 `AI_ASSISTANT_NAME`、`SALES_EMAIL_AGENT_NAME` 等配置变量，新模块要正确导入。
- `app.py` 后续对 catalog 的运行时增强（补 `department_id`、生成 `TOOL_MAP`、`INTEGRATED_RELATIVE_PATHS`）先留在 `app.py`。
- 提取后跑 compile、导入 app、打开首页和任意工具页验证。
- 不要放到 `tool_library/`，因为那是共享脚本和种子模板库。

#### 1.2 提取 catalog 相关 helper（逐步）

这些函数可以在后续逐步移到 `tool_catalog.py` 或新建的 `catalog_service.py`：
- `TOOL_MAP`、`INTEGRATED_RELATIVE_PATHS` 生成逻辑
- `_official_catalog_key`、`_script_catalog_key`、`_catalog_key_for_tool_run`
- `_catalog_preferences_for_user`、`_catalog_overrides`
- `_tool_display_name`

不要一次全搬。先提 `TOOL_CATALOG`，验证稳定后再拆 helper。

#### 1.3 提取低依赖文件归档/审计 helper

当前 `_archive_uploaded_copy`、`_log_saved_upload`、`_archive_generated_bytes`、`_archive_generated_file`、`_send_archived_bytes`、`_send_archived_file`、`_record_tool_run_event` 等逻辑是多工具共享的。

后续可拆到：

```text
file_archive.py
tool_audit.py
```

或：

```text
services/file_archive.py
services/tool_audit.py
```

拆前先列依赖：这些 helper 依赖 `g.audit_context`、runtime 路径和 analytics store。

---

### 阶段 2：按业务域拆 view model 和 service

先抽"非路由"代码，降低 route 迁移难度。

#### 2.1 包装确认

最大的业务族（30 个路由），不要第一刀迁 route。先整理 owner 文件：

已有：
- `packaging_approval_store.py`
- `processors/packaging_ai_review.py`
- `processors/packaging_reference.py`
- `templates/packaging_approval.html`
- `docs/packaging_approval_manuals/`

建议新增：
```text
services/packaging_approval_view.py          # view model
services/packaging_approval_notifications.py  # 钉钉通知
services/packaging_approval_preview.py        # PDF 预览和缩略图
```

先从纯 view model 开始。

#### 2.2 产品资料库

建议新增：
```text
services/product_library_view.py
services/product_library_assets.py
services/product_library_pdf.py
```

注意：公共 PDF route 是 auth 豁免项之一（`public_product_library_pdf`），迁移时必须确认 `AUTH_EXEMPT_ENDPOINTS`。

#### 2.3 畅想镜像

已有独立模块族（`portal_tools/changxiang_mirror/client.py`、`portal_tools/changxiang_mirror/feature_*.py`、`portal_tools/changxiang_mirror/image_importer.py`、`static/changxiang_workbench.js`）。

重点是把 app.py 中剩余的 view model、route glue 和 scheduler glue 分出来。注意畅想有同步锁、调度线程、状态文件和图片缓存。

#### 2.4 物料 ERP

建议新增：
```text
services/materials_erp_view.py
```

ERP 写入接口较多，必须有至少一组创建/更新人工测试。

#### 2.5 工资核算

工资核算是多步骤 job，不要只测页面打开。至少验证：start 三方核对 → 未匹配工序补价 → employee salary 生成 → employee editor 保存/草稿 → sheet merge 下载。

---

### 阶段 3：路由拆分

这一阶段再决定 route module 还是 Blueprint。

#### 3.1 推荐先用 route module，保留 endpoint 名

```python
# routes/finance.py
def register_routes(app):
    @app.post("/run/customs")
    def run_customs():
        ...

    @app.post("/run/domestic")
    def run_domestic():
        ...
```

在 `app.py`：

```python
from routes.finance import register_routes as register_finance_routes
register_finance_routes(app)
```

endpoint 名仍然是 `run_customs`、`run_domestic`，对 `url_for` 和权限守卫影响最小。

#### 3.2 关于 Blueprint

如果最终决定使用 Blueprint，必须显式处理 endpoint：

```python
finance_bp = Blueprint("finance", __name__)

@finance_bp.post("/run/customs", endpoint="run_customs")
def run_customs():
    ...
```

需要同步处理：
1. 所有 `url_for("login")` 是否变成 `url_for("auth.login")`
2. `AUTH_EXEMPT_ENDPOINTS` 中的 endpoint 名
3. `endpoint.startswith("admin_")` 管理员判断
4. 模板中的 `url_for(...)` 引用

不要把"引入 Blueprint"和"重命名 endpoint"混在同一次提交。

#### 3.3 推荐迁移顺序（从低风险到高风险）

1. `customs/domestic` — 简单 finance run route（最佳试点）
2. 单一采购工具 run route
3. `tools/<tool_id>` 和 `script-tools` 页面路由
4. 产品资料库
5. 物料 ERP
6. 畅想镜像
7. 包装确认（复杂度最高，最后迁）
8. **auth/account/admin 最后再动**（全站入口和权限中枢，必须在模式成熟后迁移）

推荐路由目录：

```text
routes/
├── __init__.py
├── finance.py
├── purchase.py
├── quality.py
├── packaging.py
├── product_library.py
├── changxiang.py
├── materials_erp.py
├── script_tools.py
├── salary.py
├── account.py
└── admin.py
```

每次只迁一个低风险域，验证通过再迁下一个。

---

### 阶段 4：前端拆分

#### 4.1 先做页面依赖表

当前很多模板直接加载 `static/app.js`。拆分前统计：
- 哪些页面只需要公共行为（主题、搜索、收藏）
- 哪些页面需要包装确认 proof 逻辑
- 哪些页面需要上传进度
- 哪些页面需要 label splitter / salary editor
- 哪些页面已有独立 JS（畅想镜像已有 `changxiang_workbench.js`）

#### 4.2 推荐拆分顺序

1. `static/common.js` — 主题、lucide refresh、通用菜单
2. `static/tool_common.js` — 普通工具上传进度、文件选择、按钮状态
3. `static/packaging_approval.js` — `data-proof` 逻辑，占比大、页面专用性强
4. `static/label_splitter.js` — 标贴拆分
5. `static/salary.js` — 工资核算、工资编辑页
6. 保留 `static/changxiang_workbench.js` — 畅想已有独立文件，不要重复拆

#### 4.3 不引入打包工具

继续用多 `<script defer>` 标签，避免引入 Vite/Webpack/Node 依赖。

---

### 阶段 5：统一工具模块化（长期目标）

目标：不再区分"正式网页工具"和"独立脚本工具"，所有工具统一注册，各自有独立的 owner module。

#### 5.1 目标目录结构

```text
portal_tools/
├── customs/
│   ├── manifest.py       # 工具 id、名称、部门、入口、权限
│   ├── routes.py         # 页面和运行路由
│   └── processor.py      # 或调用 processors/customs.py
├── domestic/
├── purchase_inbound/
├── label_splitter/
├── packaging_approval/
│   ├── manifest.py
│   ├── routes.py
│   ├── view_models.py
│   └── services.py
├── product_library/
├── materials_erp/
├── changxiang_mirror/
└── legacy_scripts/
    ├── bom_convert/
    │   ├── manifest.py
    │   └── adapter.py    # 包装原 tool_library/scripts 下脚本
    └── salary_reconcile/
```

#### 5.2 工具类型（kind）

| kind | 适合对象 | 说明 |
| --- | --- | --- |
| `file_transform` | 海关单、国内发票、采购备注补品名 | 上传文件，调用 processor，下载结果 |
| `script_wrapped` | BOM 转换、订单导入、KMART 订单核对 | 旧脚本通过 adapter 包装 |
| `workflow_job` | 工资核算、Checklist、翻译、标贴拆分 | 多步骤或异步 job |
| `data_app` | 产品资料库、物料 ERP、畅想镜像 | 有数据库、列表、详情、导出 |
| `approval_app` | 包装设计稿确认 | 多角色、多状态、评论、附件、通知 |
| `ai_tool` | AI 问答、外贸邮件 Agent、付款截图识别 | 依赖 AI 配置，可降级或禁用 |

统一的是"工具注册和站点外壳"，不是强行让所有工具用同一个执行函数。

#### 5.3 推进步骤

1. 先提取 `tool_catalog.py`，保留现有行为
2. 新建 `tool_registry.py`，聚合正式工具和脚本工具，不改变 URL
3. 首页、部门页、搜索、收藏逐步改读统一 registry
4. 给脚本工具生成虚拟 manifest，继续复用 `script_adapters.py`
5. 选一个简单正式工具试点 `portal_tools/<tool_id>/`
6. 选一个脚本工具试点 `portal_tools/legacy_scripts/<tool_id>/`
7. 等展示、权限、审计都稳定后，逐个迁复杂工具

关键原则：先统一"目录和元数据"，再统一"路由归属"，最后统一"执行协议"。

#### 5.4 兼容性保证

通过 alias/legacy key 保留旧链接：

```text
official:customs -> tools.customs
script:abc123 -> tools.legacy_scripts.bom_convert
old_relative_path -> new tool id
```

确保这些不失效：
- 旧 URL：`/tools/<tool_id>`、`/script-tools/<script_id>`、`/scripts/<script_id>`
- 用户收藏和最近使用
- 后台工具治理覆盖项
- 上传/下载审计记录
- 工资核算等多步骤 job 路径

---

### 阶段 6：脚本目录标准化

这是好事，但必须最后做。脚本路径同时出现在文件系统、`script_registry.json`、`script_adapters.py`、`TOOL_CATALOG.source_paths`、历史运行记录和用户收藏/偏好里。

#### 6.1 迁移前盘点

- `tool_library/script_registry.json` 中所有 path
- `script_adapters.py` 的 `MANUAL_ADAPTERS` key
- `TOOL_CATALOG.source_paths`
- README 和 PROJECT_CONTEXT 对脚本路径的引用
- 历史运行记录中的 script id / relative path

#### 6.2 先做兼容映射，再移动文件

在 `script_catalog.py` 或 `script_registry.json` 中支持别名：

```json
{
  "数据/订单导入/main.py": {
    "department": "data",
    "display_name": "订单导入",
    "legacy_paths": ["金蝶/pythonProject/订单导入.py"]
  }
}
```

先让旧路径和新路径都能解析，再做文件移动。每迁一个脚本都要验证页面、运行、下载。

---

## 四、推荐施工顺序总览

| 批次 | 内容 | 改动性质 | 优先级 |
| --- | --- | --- | --- |
| 0 | route/endpoint 快照 + smoke tests + 本地基线 | 纯增量 | 最高 |
| 1 | 提取 `tool_catalog.py` + catalog helper | 移动代码 | 高 |
| 2 | 按业务域拆 view model / service | 移动代码 | 高 |
| 3 | 路由拆分（先 route module） | 改变路由注册方式 | 中 |
| 4 | 前端 JS 拆分 | 移动代码 | 中 |
| 5 | 统一工具模块化（`portal_tools/`） | 新增抽象 | 低（长期） |
| 6 | 脚本目录标准化 | 移动文件 + 兼容 | 低（最后） |

---

## 五、每次改动后的最小验证

```bash
# 编译检查
python3 -m compileall app.py routes services processors tool_catalog.py script_catalog.py script_adapters.py script_runner.py

# 路由数量不变（如果没改路由）
python3 - <<'PY'
from app import app
print(len(list(app.url_map.iter_rules())))
PY

# 健康检查
curl http://127.0.0.1:8765/health
```

页面验证至少打开：
- `/login`、`/`、`/tools/customs`
- `/script-tools/<一个可运行脚本 id>`
- `/account/workbench`
- 管理员后台用户页（后台隐藏路径从 `.runtime/本地敏感配置记录.md` 读取）

---

## 六、不改什么

- **不换框架。** Flask + SQLite + Gunicorn + Nginx 对当前场景合理。
- **不换数据库。** SQLite 够用。换 PostgreSQL 是性能需求驱动，不是架构驱动。
- **不引入前端框架。** vanilla JS 够用，React/Vue 会大幅增加构建链和维护成本。
- **不强制类型化。** 现有 `from __future__ import annotations` 已开好头，但给两万行 app.py 加完整类型标注不优先。
- **不拆分微服务。** 一个进程跑 Flask 是正确的选择。

---

## 七、成功标准（分阶段）

### 短期（阶段 0-1 完成后）
- `tool_catalog.py` 已提取
- 至少 5 个 smoke test 可运行
- `app.py` 路由数量和 endpoint 清单不变
- 首页、登录、一个正式工具、一个脚本工具、`/health` 验证通过

### 中期（阶段 2-4 完成后）
- 至少一个低风险业务域的 route/service 离开 `app.py`
- endpoint 兼容，`url_for` 引用不变
- `app.py` 减少 1,000-2,000 行
- 包装确认、产品资料库、畅想、物料 ERP 至少各有自己的 service/view 模块
- `static/app.js` 中页面专用逻辑明显减少
- 新增工具不再默认往 `app.py` 堆大块代码

### 长期（阶段 5-6 完成后）
- `app.py` 只保留 app setup、全局 guard、注册、少量兼容 glue
- 大业务域有独立 route + service + store + template + static owner
- 脚本目录有兼容迁移机制和清晰规范
- 架构拆分后线上服务无中断、历史链接和用户收藏不失效

---

## 八、敏感边界和禁止事项

1. 不提交 `.runtime/`，不 rsync `.runtime/` 到服务器
2. 不用项目内 `tool_library/data` 覆盖线上 `/var/lib/local-tools-portal` 真实数据
3. 不把 `.runtime/本地敏感配置记录.md` 的内容复制到任何新文档
4. 不把 API key、密码、Webhook、私钥写入 Git 或聊天回复
5. 不在没做 route/endpoint 快照的情况下大规模替换 `@app.route`
6. 不先迁 auth/admin（全站入口和权限中枢）
7. 不先迁包装确认 30 个路由（复杂度最高）
8. 后台隐藏路径不从文档直接读取，统一从 `.runtime/本地敏感配置记录.md` 现场读取

---

## 九、文件归位参考

| 类型 | 推荐位置 | 备注 |
| --- | --- | --- |
| 工具目录声明 | `tool_catalog.py` | 从 app.py 提出 |
| 统一工具 registry | `tool_registry.py` | 聚合正式+脚本工具，长期新增 |
| 独立工具模块 | `portal_tools/<tool_id>/` | 长期目标 |
| 旧脚本工具包装 | `portal_tools/legacy_scripts/<tool_id>/` | 保留原脚本路径 |
| 部门/子分组 | `department_catalog.py` | 已有 |
| 业务处理 | `processors/*.py` | 已有 |
| 数据库 | `*_store.py` | 已有 |
| 跨工具文件归档 | `file_archive.py` 或 `services/file_archive.py` | 后续新增 |
| 工具审计 | `tool_audit.py` 或 `services/tool_audit.py` | 后续新增 |
| 页面 view model | `services/<feature>_view.py` | 不要继续塞 app.py |
| 路由 | `routes/*.py`（先 route module） | 每域一个文件 |
| 模板 | `templates/*.html` | 已有 |
| 前端公共逻辑 | `static/common.js` | 后续拆 |
| 页面专用 JS | `static/<feature>.js` | 包装确认、工资、标贴等 |
| 共享脚本扫描/适配/执行 | `script_catalog.py` / `script_adapters.py` / `script_runner.py` | 已有 |
| 种子模板 | `tool_library/data/` | 不等于 runtime 数据 |
| 本地 runtime | `.runtime/` | 不提交、不发布 |
| 线上 runtime | `/var/lib/local-tools-portal` | 真实持久数据 |
