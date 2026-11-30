# 前端资产地图与截图基线

验证日期：2026-07-21（Asia/Shanghai）

本文记录当前前端 owner、专用资产边界和可重复的浏览器验收范围。它不是拆分计划的完成证明；`static/app.js` 与 `static/styles.css` 仍承载多个页面族，后续拆分必须先保留等价截图与交互回归。

## 资产体量

| 文件 | 行数 | 当前 owner / 用途 |
| --- | ---: | --- |
| `static/styles.css` | 26669 | 全站壳层、首页、部门、标准/专用工具、账户、后台和多个遗留页面族的共享样式。 |
| `static/app.js` | 6888 | 全站导航、标准工具上传/进度及多个专用页面的共享交互。 |
| `static/admin_storage.css` | 632 | 管理后台存储监控的容量卡片、分类、亮色/暗色告警和手机单列布局。 |
| `static/admin_storage.js` | 162 | 管理后台存储数据的定时读取、手动强制刷新、分类状态和无障碍状态同步。 |
| `static/ai_sales_development.css` | 2731 | AI 外贸开发工作台、活动/客户/邮件/CRM/审计视图与手机布局。 |
| `static/ai_sales_development.js` | 192 | AI 外贸开发的本地筛选、折叠面板、重复提交保护、高风险确认、证据定位和手机导航。 |
| `static/changxiang_analysis_reports.css` | 824 | 畅想分析报表、指标卡和图表工作区。 |
| `static/changxiang_dashboard.css` | 915 | 畅想首页业务卡片的专用布局和桌面比例。 |
| `static/changxiang_dashboard.js` | 305 | 畅想业务卡片刷新、展开/关闭、计数与时间档交互。 |
| `static/changxiang_document_operations.css` | 151 | 畅想单证附件、导入预览和打印操作。 |
| `static/changxiang_document_operations.js` | 343 | 畅想单证附件、导入批次和回滚交互。 |
| `static/changxiang_feature_workspaces.js` | 145 | 畅想专用功能工作区切换与声明式交互。 |
| `static/changxiang_mirror_modal.css` | 128 | 畅想详情弹层专用样式。 |
| `static/changxiang_module_workspace.css` | 827 | 畅想模块列表、详情、筛选、分页、导出与本地缓存图片工作区。 |
| `static/changxiang_operations.css` | 229 | 畅想本地运行域操作面板和审计视图。 |
| `static/changxiang_operations.js` | 748 | 畅想本地运行域命令、幂等、版本与审计交互。 |
| `static/changxiang_workbench.js` | 2821 | 畅想工作台菜单、模块、筛选、详情及表格交互。 |
| `static/vendor/lucide/lucide.min.js` | 固定版本 | 全站图标的本地 UMD 运行时；版本、来源、校验值和许可证见同目录 `NOTICE.txt` / `LICENSE`。 |

这些行数是本次发布 gate 的快照；`docs/CURRENT_STATE.md` 是规模数字的唯一汇总入口。

## 页面族与 owner

| 页面族 | 代表模板 | 资产 / owner |
| --- | --- | --- |
| 首页、部门、标准工具、共享脚本 | `index.html`, `department.html`, `tool.html`, `script.html` | `styles.css`, `app.js`, `catalog/`；标准工具表单优先，使用说明默认折叠。 |
| AI 外贸开发 | `ai_sales_development.html` | 公共账号壳层 + `ai_sales_development.css/js`；业务 owner 为 `portal_tools/ai_sales_development/`，外部搜索、263 收发、追踪和调度默认关闭。 |
| AI 助手、销售邮件、Checklist / 规格书 | `assistant.html`, `sales_email_agent.html`, `quality_checklist_spec_agent.html` | `styles.css`, `app.js` 与对应 `portal_tools/quality/` / 会话 owner。 |
| 财务、采购、质检专用工具 | `purchase_*.html`, `inspection_*.html`, `mark_tools.html`, `label_splitter.html` | 公共资产加对应 `portal_tools/`、`processors/` owner。 |
| Ecosurety | `ecosurety_components.html` | 公共资产；页面专用逻辑保留在模板/公共交互的受控区域。 |
| 产品定义 Brainstorm | `design_brainstorm.html` | 公共资产，业务 owner 为 `portal_tools/design_brainstorm/`。 |
| 产品资料库 | `product_library.html` | 公共资产，业务 owner 为 `portal_tools/product_library/` 与 `product_library_store.py`。 |
| 包装审批 | `packaging_approval.html`, `admin_packaging_approval.html` | 公共资产，业务 owner 为 `portal_tools/packaging_approval/`；仍有遗留 seam 在 `app.py`。 |
| 柬埔寨物料 ERP | `materials_erp.html` | 公共资产，业务 owner 为 `portal_tools/materials_erp/` 与 `materials_erp_store.py`。 |
| 畅想镜像 | `changxiang_mirror.html` 及 6 个专用子模板 | 公共壳层 + 11 份畅想专用 CSS/JS；业务 owner 为 `portal_tools/changxiang_mirror/` 及三个运行域包。 |
| 管理后台 | `admin_*.html` | 公共资产，owner 为 `portal_tools/admin_console/`；存储页另用 `admin_storage.css/js`，后台真实 URL 不写入文档和截图清单。 |
| 登录、初始化、账户 | `login.html`, `setup_admin.html`, `account_*.html` | 以 `styles.css` 为主；认证 owner 仍在全局 guard/store。 |

## 当前拆分边界

- 畅想 dashboard/workbench/modal、分析、单证、模块工作区和本地运行操作已有专用资产；新增畅想交互优先进入这些文件，不回灌公共 `app.js`。
- AI 外贸开发的视图与交互已完全收口到专用模板和 CSS/JS；该页面不引入外域运行时资产，也不在前端暴露提供商密钥或邮箱凭据。
- 存储页已从公共 `app.js` 拆出轮询和刷新逻辑；后续容量分类、告警或清理预览只能进入 `admin_storage.css/js` 与 `portal_tools/admin_console/storage.py`，不能在公共资产中重新建立第二套口径。
- 包装审批仍是公共资产中体量最大的业务族之一。下一次拆分必须围绕“创建项目 → 上传版本 → 审核决定 → 归档”的完整闭环，并保留桌面/手机基线。
- 产品资料库、物料 ERP 与包装审批已有稳定类名前缀，可以按页面族逐步抽离；每次只迁移一个 owner，不能同时改视觉和数据行为。
- 首页、部门页、标准工具壳层共用布局较多，暂不为追求文件数量而机械拆分。
- 全站页面不得从外域执行运行时脚本。Lucide 已固定为本地 1.24.0，禁止重新引入 `unpkg`、`@latest` 或模板内动态 CDN loader；浏览器验收应在阻断外域请求时仍能生成 `svg.lucide`。

## 两层浏览器基线

### 代表性桌面/手机截图

```bash
node tests/visual_baseline/capture_frontend_baseline.mjs
```

覆盖首页、采购部门、海关单汇总、Ecosurety、产品定义 Brainstorm；每页生成 1440×1000 与 390×844 两个 viewport，共 10 张图和一个 `manifest.json`。2026-07-15 本轮结果为 10/10 HTTP 200，外域请求、同源资源失败、console error/warning 和未渲染 Lucide placeholder 均为 0；共确认 712 个 `svg.lucide`，人工抽查未见空白页、页面级横向溢出或阻断性错位。

### 全站手机可用性巡检

```bash
node tests/visual_baseline/capture_mobile_usability.mjs
```

脚本在临时 runtime 建立测试管理员，巡检 390×844 下的 34 条页面路径，覆盖：首页、部门、账户、AI 助手、销售邮件、Checklist、英文 PDF 翻译、标准/脚本工具、产品资料库、ERP、Brainstorm、包装审批、畅想、工资、质检、后台等页面族。它检查：

- HTTP 与最终 URL，防止受保护页面意外回到登录页；
- `document.scrollWidth`，区分页面级溢出与表格自身的受控横向滚动；
- 首屏可操作元素尺寸和非滚动容器中的裁切；
- 页面文本非空、console/page error；
- 安全的 focus 或 `<details>` 展开/收起交互；
- 标准工具主操作是否进入首屏。

发布门禁按 390×844、400×740、1404×768 三个尺寸各巡检 34 条路径；每次改动后以最新 manifest 中的 HTTP、页面级 `overflow`、`clipped actions` 和 console/page errors 为准，任一 console/page error 或可操作元素裁切都会让脚本以失败状态退出。英文 PDF 翻译与海关单汇总主按钮必须完整位于首屏，宽表保留卡片内受控横向滚动，这不等于页面级溢出。

截图与 manifest 写入 `output/`，已被 Git 忽略，不进入代码发布。

## 修改门槛

拆分或修改公共前端资产前后至少满足：

- 临时 runtime 启动，不读取或改写真实 `.runtime`；
- 两个浏览器脚本生成完整 manifest，且代表页面经过人工看图；
- 桌面/手机无空白、错误登录跳转、页面级横向溢出和不可达主操作；
- `node --check`、`compileall`、全量 `unittest`、route snapshot 与 `git diff --check` 通过；
- 模板/静态资产依赖测试确认没有外部运行时脚本，Lucide 本地资产、版本说明和许可证齐全；
- 专用页面的数据/权限测试继续通过，截图不能替代业务正确性验证。
