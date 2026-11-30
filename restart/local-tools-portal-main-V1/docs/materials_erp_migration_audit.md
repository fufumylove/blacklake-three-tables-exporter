# 柬埔寨物料 ERP 迁移审计

日期：2026-06-16，2026-06-17 更新；2026-07-10 复核

## 结论

`materials_erp` 是当前复杂模块迁移的第二站。它同时覆盖页面工作台、页签状态、模板下载、CSV 导出、供应商、单位、物料、BOM、采购、销售、自动出库和手工出库，写入路径都依赖同一套 runtime SQLite。

本阶段已完成 route + view-model + 操作日志 service 低风险迁移：14 个 route 已迁到 `portal_tools/materials_erp/routes.py`，页面状态、页签、筛选、CSV 和工作台 view model 已迁到 `portal_tools/materials_erp/view_model.py`，操作日志记录胶水已迁到 `portal_tools/materials_erp/service.py`。`app.py` 只保留数据层、当前用户、当前请求路径等依赖注入包装，裸 endpoint、URL 和 methods 均保持不变，没有改成 Blueprint 命名空间。

2026-07-10 复核时，14 个 route、owner、裸 endpoint、登录保护和 `_require_feature_access("materials_erp", ...)` 权限边界仍与本文一致；正式发布基线仍以 `docs/CURRENT_STATE.md` 和 `tests/route_snapshot.json` 为准。

## 当前路由合同

| URL | endpoint | methods | 迁移风险 |
| --- | --- | --- | --- |
| `/materials-erp` | `materials_erp_home` | GET | 页面上下文依赖工具目录、工作台 view model、页签 session 和功能授权 |
| `/materials-erp/tab/close` | `close_materials_erp_tab` | GET | 修改 session 中的 ERP 页签状态 |
| `/materials-erp/save` | `save_materials_erp_workspace` | GET | 保存当前 session 页签状态并回跳 |
| `/materials-erp/template` | `download_materials_erp_template` | GET | 按 view 生成 CSV 模板并归档下载事件 |
| `/materials-erp/export` | `export_materials_erp_data` | GET | 读取 SQLite，多 view 过滤并导出 CSV |
| `/erp/materials-erp/suppliers` | `create_materials_erp_supplier_route` | POST | 新增供应商、写操作日志、失败也记录 |
| `/erp/materials-erp/units` | `create_materials_erp_unit_route` | POST | 新增计量单位、写操作日志 |
| `/erp/materials-erp/materials` | `create_materials_erp_material_route` | POST | 新增物料主数据，影响库存和 BOM 选择项 |
| `/erp/materials-erp/materials/update` | `update_materials_erp_material_route` | POST | 更新物料启停、库存阈值和默认供应商 |
| `/erp/materials-erp/boms` | `create_materials_erp_bom_route` | POST | 多行 BOM 写入，依赖物料外键 |
| `/erp/materials-erp/purchases` | `create_materials_erp_purchase_route` | POST | 采购入库，影响库存可用量 |
| `/erp/materials-erp/sales` | `create_materials_erp_sales_route` | POST | 销售订单，依赖 BOM |
| `/erp/materials-erp/outbound` | `create_materials_erp_outbound_route` | POST | 按销售订单和 BOM 自动扣料 |
| `/erp/materials-erp/outbound/manual` | `create_materials_erp_manual_outbound_route` | POST | 手工多行出库，影响库存可用量 |

## 状态和依赖

- 持久数据在 `MATERIALS_ERP_STATE_DIR` 和 `MATERIALS_ERP_DB_PATH`，线上对应 `/var/lib/local-tools-portal/materials_erp`。
- 数据层已经独立在 `materials_erp_store.py`，包括建表、列表、创建、更新、出入库、日志和 dashboard 指标。
- 页面 view model 已独立在 `portal_tools/materials_erp/view_model.py`，包括当前 view/mode、页签 session、搜索过滤、CSV bytes 和 dashboard 上下文构造。
- 操作日志 service 已独立在 `portal_tools/materials_erp/service.py`，通过 `MaterialsErpOperationDeps` 注入 store、当前用户和当前请求路径。
- 页面在 `templates/materials_erp.html`，样式和交互仍集中在 `static/styles.css`、`static/app.js` 的 ERP 区段。
- 工具入口 `/tools/materials_erp` 通过 renderer redirect 到 `/materials-erp`。
- 所有 ERP 页面和写入接口都继续走登录保护和 `_require_feature_access("materials_erp", ...)`；管理员默认有权限，普通用户由后台功能授权表控制。
- ERP 没有公开 auth exempt endpoint，和产品资料库公开 PDF 的边界不同。

## 已补安全网

新增 `test_materials_erp_routes_use_module_with_workflow_baseline`，覆盖：

- 当前 14 个 ERP route 由 `portal_tools.materials_erp.routes` 注册；
- 当前 ERP view model 由 `portal_tools.materials_erp.view_model` 提供，并通过 `MaterialsErpViewModelDeps` 注入 store/helper；
- 当前 ERP 操作日志 helper 由 `portal_tools.materials_erp.service` 提供，并通过 `MaterialsErpOperationDeps` 注入 store/helper；
- 管理员可打开 `/materials-erp` dashboard 和 `/materials-erp?view=inventory`；
- `/materials-erp/template?view=inventory` 可下载 CSV 模板；
- 管理员可新增供应商、单位和物料；
- 新增供应商、单位和物料后，操作日志仍会写入对应成功记录；
- `/materials-erp/export?view=inventory&q=...` 可导出刚创建的物料；
- `/materials-erp/save?view=inventory` 保持回跳合同。

## 已完成迁移

- 已建 `portal_tools/materials_erp/routes.py` 和 `MaterialsErpRouteDeps`。
- 已迁出 14 个 route，保留原 URL、endpoint 和 methods。
- 已建 `portal_tools/materials_erp/view_model.py` 和 `MaterialsErpViewModelDeps`。
- 已迁出页面 view model、页签 session helper、搜索过滤和 CSV bytes helper。
- 已建 `portal_tools/materials_erp/service.py` 和 `MaterialsErpOperationDeps`。
- 已迁出操作日志记录 helper，`app.py` 只保留 `_record_materials_erp_operation()` 依赖注入 wrapper。
- `app.py` 继续保留 `_materials_erp_view_model()` 依赖包装，避免同时移动库存、BOM 和出入库业务规则。

## 后续建议

1. 后续可继续把写入 route 的表单字段解析分批迁到 `portal_tools/materials_erp/service.py`，但每次只动一个写入路径并复跑 ERP workflow baseline。
2. 表单解析迁出前，先为对应写入路径补成功和失败日志断言，避免静默改变用户提示或审计记录。
3. 前端 `erp-*` CSS/JS 拆分放到 route/service 稳定之后，并先复跑 `docs/frontend_asset_map.md` 里的截图基线。

## 不要在本阶段做

- 不要覆盖 `.runtime/materials_erp` 或线上 `/var/lib/local-tools-portal/materials_erp`。
- 不要把 ERP endpoint 改成 `materials_erp.*`。
- 不要改变 `/tools/materials_erp` 到 `/materials-erp` 的 redirect。
- 不要绕过 `_require_feature_access("materials_erp", ...)`。
- 不要在后续 service/view-model 迁移时同步改动库存、BOM、出入库业务规则。
