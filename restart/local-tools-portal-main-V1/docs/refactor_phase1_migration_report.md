# 工具站第一阶段重构迁移报告

> **历史迁移账本。** 本文中的 17/43 个测试、旧工具数、旧 `final_revise` 状态和单次线上验证只描述当时批次，不能代表当前基线。当前事实请看 [`CURRENT_STATE.md`](CURRENT_STATE.md)；新的发布必须重新验证正式 checkout、测试、路由快照和线上状态。

日期：2026-06-16，2026-06-17 更新，2026-06-18 更新，2026-07-03 更新

## 范围

本阶段按 `网站重构执行计划-Codex修订版.md` 的 Phase 0 到 Phase 4 施工，目标是先建立安全网，再迁出低风险路由模块。`product_library`、`materials_erp`、后台观测页、后台账号/维护/工具治理写入页、标贴拆分、抽查报告填表、采购进仓/供应商简称/派货资料、工资核算已迁出到独立 owner；`changxiang_mirror` 已迁出 route owner、页面/导出 service 和 status service，sync job 与调度线程兼容入口仍保留在 `app.py`；`dingtalk` 与 `design_brainstorm` 也已归入对应 `portal_tools/` package；`packaging_approval` 已迁出钉钉通知/待办/提醒 service 和页面 view model，route、写入主流程、状态机和文件处理仍留在 `app.py`；尚未迁移 `auth` 或 `account`。

## 已完成

- 建立 `tests/test_baseline.py` 和 `tests/route_snapshot.json`，固定当前 URL / endpoint / methods 合同。
- 将正式工具目录迁到 `catalog/official_tools.py`，`app.py` 不再直接持有 `TOOL_CATALOG`。
- 将工具页渲染调度迁到 `catalog/renderers.py`，减少 `tool_page()` 的长分支。
- 新增 `portal_tools/finance/routes.py`，迁出 `run_customs`、`run_domestic`。
- 新增 `portal_tools/ecosurety_components/routes.py`，迁出 `run_ecosurety_components`、`ecosurety_components_home`、`download_ecosurety_components_template`、`import_ecosurety_components`。
- 新增 `portal_tools/quality/routes.py`，迁出 `download_inspection_spot_auditors`、`save_inspection_spot_auditors`、`download_inspection_spot_template`、`download_inspection_spot_result`、`run_inspection_spot_report`，并继续迁出质量 Checklist/规格书与英文翻译 AI 的 API/运行路由。
- 新增 `portal_tools/quality/service.py`，迁出抽查报告填表 view-model、审核员/工厂绑定、结果元数据，以及质量 Checklist/规格书与英文翻译 AI 的 view-model、job 状态、上传保存和后台 worker helper。
- 新增 `portal_tools/purchase/routes.py`，迁出 `download_purchase_supplier_map`、`save_purchase_supplier_map`、`run_purchase_inbound`、`run_purchase_dispatch`、`run_purchase_supplier_split`。
- 新增 `portal_tools/purchase/service.py`，迁出采购进仓和供应商简称页面 view-model、运行模板 ensure、供应商简称读写和冲突提示。
- 新增 `portal_tools/salary_reconcile/routes.py`，迁出工资核算状态/job helper、员工工资网页编辑 helper 和 10 个工资核算脚本工具 route，并保留所有 URL、endpoint 和 methods。
- 新增 `portal_tools/label_splitter/routes.py`，迁出标贴拆分索引、运行、产品映射下载和产品映射保存 route。
- 新增 `portal_tools/label_splitter/service.py`，迁出标贴拆分产品映射读取、SKU 规格匹配、页面 view-model 和 job 状态缓存 helper。
- 新增 `portal_tools/product_library/routes.py`，迁出产品资料库 14 个 route，并保留所有 URL、endpoint 和 methods。
- 新增 `portal_tools/product_library/view_model.py`，迁出产品资料库页面 view model、公开字段、PDF/QR、附件展示和文件名校验 helper。
- 新增 `portal_tools/product_library/importer.py`，迁出产品资料库 Excel/ZIP 导入解析、附件匹配和导入日志写入。
- 新增 `portal_tools/product_library/inbox.py`，迁出产品资料库原始资料 inbox 文件保存、危险扩展名过滤和上传清单生成。
- 新增 `portal_tools/product_library/permissions.py`，迁出产品资料库维护权限判断和后台用户页 editor map 生成。
- 新增 `portal_tools/materials_erp/routes.py`，迁出 ERP 14 个 route，并保留所有 URL、endpoint 和 methods。
- 新增 `portal_tools/materials_erp/view_model.py`，迁出 ERP 页面 view model、页签 session、搜索过滤和 CSV helper。
- 新增 `portal_tools/materials_erp/service.py`，迁出 ERP 操作日志记录 helper，并保留 `app.py` 侧依赖注入 wrapper。
- 新增 `portal_tools/admin_console/routes.py`，迁出后台文件记录、AI 记录、工具用量、钉钉使用看板、存储页、账号管理、维护中心和工具治理写入页 route，并保留所有 URL、endpoint 和 methods。
- 新增 `portal_tools/changxiang_mirror/routes.py`，迁出畅想数据镜像页面、详情跳转、图片/缩略图、行数据、刷新、同步、远端推送和导出 route，并保留所有 URL、endpoint 和 methods。
- 新增 `portal_tools/changxiang_mirror/service.py`，迁出畅想镜像页面 view model、模块工作区、字段/卡片/筛选辅助、详情数据拼装和导出 workbook bytes。
- 新增 `portal_tools/changxiang_mirror/status.py`，迁出畅想同步/详情/调度状态 JSON 读写、自动同步时间判断和运行中超时状态判断。
- 将顶层 `changxiang_*`、`dingtalk_*`、`design_brainstorm_*` 文件归入 `portal_tools/changxiang_mirror/`、`portal_tools/dingtalk/`、`portal_tools/design_brainstorm/`，并更新 import 路径。
- 新增 `portal_tools/packaging_approval/notifications.py`，迁出包装确认钉钉机器人配置、消息格式化、接收人解析、钉钉待办同步、审核提醒状态和提醒调度。
- 新增 `portal_tools/packaging_approval/view_model.py`，迁出包装确认版本视图、工作日倒计时、审核人进度、项目卡片、我的待办和页面总 view model。
- 新增 `docs/materials_erp_migration_audit.md`，补齐 ERP 迁移审计和 workflow baseline。
- 更新 `README.md`，将正式网页工具数量同步为 23 个，并补充 Ecosurety 组件填报导出、产品定义 Brainstorm。

## 保持不变

- 已迁出路由的 URL、endpoint 和 methods 保持不变。
- 旧工具 endpoint 继续使用裸名，没有改成 Blueprint 命名空间。
- 模板变量保持原调用路径；Ecosurety 页面上下文仍由 `app.py` 的 `_ecosurety_components_page_context()` 提供。
- 产品资料库公开 PDF endpoint `public_product_library_pdf` 继续保持 auth exempt。
- ERP 继续没有公开 auth exempt endpoint，所有页面和写入接口保留 `_require_feature_access("materials_erp", ...)`。
- `.runtime/` 和线上 `/var/lib/local-tools-portal` 没有被代码同步覆盖。

## 验证

- `final_revise`：本轮工资核算迁移后，`compileall` 通过，`unittest` 43 个测试通过，`git diff --check` 通过。
- 正式目录：本轮工资核算迁移同步后，`compileall` 通过，`unittest` 43 个测试通过，`git diff --check` 通过。
- `final_revise`：本轮包装确认 view model 迁移后，`compileall` 通过，`unittest` 17 个测试通过，`git diff --check` 通过。
- 正式目录：从 `final_revise` 同步后，`compileall` 通过，`unittest` 17 个测试通过，`git diff --check` 通过。
- 线上：本轮部署后 `/health` 返回 200，`/login` 返回 200，`/packaging-approval` 匿名访问继续 302 到登录页。
- 服务器代码目录：确认包装确认通知 service 与 view model 加载路径正确，用临时 runtime 跑 17 个 baseline 测试通过。

## 后续建议

- 前端截图基线和页面资产地图已补齐，拆 `static/app.js`、`static/styles.css` 前继续复跑基线。
- `product_library` route、view model、导入、inbox 和权限 service 已迁出；后续产品资料库再动应优先补更细截图/权限基线。
- `portal_tools/quality/routes.py` 已接管抽查报告填表、质量维护表、Checklist/规格书 AI 和英文翻译 AI 的路由；抽查报告 view-model/result helper 和质量 AI job 状态/后台 worker helper 已迁入 `portal_tools/quality/service.py`。
- `portal_tools/purchase/routes.py` 和 `portal_tools/purchase/service.py` 已接管采购进仓、供应商简称、派货资料和按供应商拆分；后续采购相关修改优先落在这个 owner。
- `portal_tools/label_splitter/routes.py` 和 `portal_tools/label_splitter/service.py` 已接管标贴拆分页面、索引、运行和产品映射。
- `materials_erp` route、view model 和操作日志 service 已迁出，下一步可按单个写入路径继续抽表单解析 helper。
- `portal_tools/admin_console/routes.py` 已接管后台观测页、账号管理、维护中心和工具治理写入页；包装确认后台仍单独留待后续审计。
- 复杂模块继续分批迁移：`changxiang_mirror` 已完成 route 层、页面/导出 service 和 status service，下一步建议拆 snapshot diff 或 sync job service，并继续保留 `app._run_changxiang_sync_job` 兼容入口；`packaging_approval` 已完成通知/待办/提醒和页面 view model 两刀，后续可继续拆详情页 AI/批注视图或后台包装确认管理页。
- `auth` 和 `account` 仍放在更后面，迁移前需要单独画权限和 endpoint 依赖图。
