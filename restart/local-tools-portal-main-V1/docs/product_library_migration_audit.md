# 产品资料库迁移审计

日期：2026-06-16，2026-06-17 更新；2026-07-10 更新

## 结论

`product_library` 已作为复杂子应用迁移的第一站，14 个 route 已迁到 `portal_tools/product_library/routes.py`。页面 view model、公开字段、客户版 PDF、二维码 PDF、附件路径校验、安全文件名和 Excel 导出 helper 已迁到 `portal_tools/product_library/view_model.py`。Excel/ZIP 导入解析、附件匹配和导入日志写入已迁到 `portal_tools/product_library/importer.py`。原始资料 inbox 上传保存、危险扩展名过滤和上传清单生成已迁到 `portal_tools/product_library/inbox.py`。维护权限判断和 editor map 已迁到 `portal_tools/product_library/permissions.py`。本阶段没有 Blueprint 化，仍用裸 endpoint 注册，模板里的 `url_for("product_library_home")` 等调用保持不变。

截至 2026-06-17，本阶段产品资料库低风险瘦身先收口：route、view model、导入、inbox 和权限判断已经离开 `app.py`，继续拆 CSS/JS 或更细胶水前需要先建立截图基线和更细的后台权限验收，不能为了行数继续扩大产品资料库变更面。

### 2026-07 条码与预览更新

- `product_library_store.py` 已为产品表增加 `barcode` 字段和兼容迁移；列表、搜索、创建和更新都会读写产品条码。
- Excel 模板、导入和导出已支持“产品条码 / 条码 / barcode / APN / EAN”等表头；未提供条码时保留已有值，避免旧批次导入误清空。
- 产品资料页和公开字段已支持展示条码。
- `/product-library/products/<product_id>/qr` 仍保持原 URL，但现在返回浏览器内联 PDF 预览；单页同时包含公开链接二维码和 Code128 产品条码，条码为空时回退使用 keycode。
- 该改动不改变 `/product-library/public/<token>.pdf` 的匿名白名单边界；其他产品资料库页面仍默认要求登录。

## 当前路由合同

| URL | endpoint | methods | 迁移风险 |
| --- | --- | --- | --- |
| `/product-library` | `product_library_home` | GET | 页面上下文依赖工具目录、脚本目录、view model |
| `/product-library/template` | `download_product_library_template` | GET | 下载归档依赖 `_send_archived_bytes` |
| `/product-library/export` | `export_product_library_data` | GET | 依赖公开 PDF URL、附件聚合、Excel 生成 |
| `/product-library/products` | `create_product_library_product_route` | POST | 写库、上传归档、审计事件 |
| `/product-library/products/<product_id>` | `update_product_library_product_route` | POST | 写库、上传归档、锚点回跳 |
| `/product-library/public-fields` | `update_product_library_public_fields_route` | POST | 批量写库、权限保护 |
| `/product-library/products/<product_id>/qr` | `download_product_library_qr_pdf` | GET | PDF/二维码生成 |
| `/product-library/products/<product_id>/delete` | `delete_product_library_product_route` | POST | 软删除 |
| `/product-library/assets/<asset_id>/delete` | `delete_product_library_asset_route` | POST | 删除数据库记录和 runtime 文件 |
| `/product-library/public/<token>.pdf` | `public_product_library_pdf` | GET | 唯一 auth exempt 公开入口 |
| `/product-library/import` | `import_product_library_products` | POST | Excel/ZIP 导入、批次记录、附件匹配 |
| `/product-library/inbox` | `upload_product_library_inbox` | POST | 多文件原始资料保存、危险扩展名过滤 |
| `/product-library/assets/<asset_id>/download` | `download_product_library_asset` | GET | runtime 文件下载 |
| `/product-library/assets/<asset_id>/preview` | `preview_product_library_asset` | GET | 图片预览 |

## 状态和依赖

- 持久数据在 `PRODUCT_LIBRARY_STATE_DIR` 和 `PRODUCT_LIBRARY_DB_PATH`，线上对应 `/var/lib/local-tools-portal/product_library`。
- 数据层已独立在 `product_library_store.py`。
- 页面 view model 和文件展示 helper 已独立在 `portal_tools/product_library/view_model.py`。
- Excel/ZIP 导入解析已独立在 `portal_tools/product_library/importer.py`，由 `ProductLibraryImportDeps` 注入 store、当前用户和附件写入 helper。
- 原始资料 inbox 文件保存已独立在 `portal_tools/product_library/inbox.py`，route 仍负责权限、审计、批次记录和 flash。
- 产品资料库维护权限判断已独立在 `portal_tools/product_library/permissions.py`，由 `ProductLibraryPermissionDeps` 注入当前用户、admin 判断和 editor permission store。
- 页面在 `templates/product_library.html`，样式集中在 `static/styles.css` 的 `.product-library-*` 区段。
- 当前 `AUTH_EXEMPT_ENDPOINTS` 只豁免 `public_product_library_pdf`，其他页面和操作都应继续走登录保护。
- 管理员默认有维护权限，普通用户权限由 `product_library_editors` 控制，后台用户页会调用 `_product_library_editor_map()`。

## 已补安全网

新增 `test_product_library_routes_use_module_with_workflow_baseline`，覆盖：

- 当前产品资料库 route 由 `portal_tools.product_library.routes` 注册；
- 当前产品资料库 view model 由 `portal_tools.product_library.view_model` 提供，并通过 `ProductLibraryViewModelDeps` 注入 store/helper；
- 当前产品资料库导入解析由 `portal_tools.product_library.importer` 提供，并通过 `ProductLibraryImportDeps` 注入 store/helper；
- 当前产品资料库原始资料 inbox 保存由 `portal_tools.product_library.inbox` 提供，并返回 `ProductLibraryInboxSaveResult`；
- 当前产品资料库维护权限判断由 `portal_tools.product_library.permissions` 提供，并通过 `ProductLibraryPermissionDeps` 注入 store/helper；
- `/product-library` 登录后可打开；
- `/product-library/template` 可下载 Excel；
- 管理员默认可维护产品资料库，普通用户默认不可维护，后台授权后普通用户可维护；
- 管理员可通过 `/product-library/products` 新建一条产品；
- 管理员可通过 `/product-library/import` 上传 Excel 导入产品，并写入成功批次；
- 管理员可通过 `/product-library/inbox` 上传普通原始资料，危险 `.py` 文件会跳过，成功批次和 inbox 文件会落盘；
- `/product-library/assets/<asset_id>/download` 和 `/product-library/assets/<asset_id>/preview` 仍可下载/预览已上传附件；
- `/product-library/export` 可按 keycode 导出 Excel；
- `/product-library/public/<token>.pdf` 在清空登录 session 后仍可公开访问并返回 PDF。

## 已完成迁移

- 已建 `portal_tools/product_library/routes.py` 和 `ProductLibraryRouteDeps`。
- 已迁出 14 个 route，保留原 URL、endpoint 和 methods。
- 已建 `portal_tools/product_library/view_model.py` 和 `ProductLibraryViewModelDeps`。
- 已迁出页面 view model、公开字段选项、客户版 PDF、二维码 PDF、附件路径校验、安全文件名、Excel 导出 helper。
- 已建 `portal_tools/product_library/importer.py` 和 `ProductLibraryImportDeps`。
- 已迁出 Excel/ZIP 导入解析、附件匹配和导入日志写入。
- 已建 `portal_tools/product_library/inbox.py` 和 `ProductLibraryInboxSaveResult`。
- 已迁出原始资料多文件保存、危险扩展名过滤、相对路径清洗、重复文件名避让、上传清单写入和 summary 生成。
- 已建 `portal_tools/product_library/permissions.py` 和 `ProductLibraryPermissionDeps`。
- 已迁出维护权限判断、普通用户 editor permission 读取和后台用户页 editor map 生成。
- `app.py` 保留产品库 runtime/store/current-user 依赖包装、未授权 redirect/flash 和路由依赖装配。

## 后续建议

1. 产品资料库低风险主逻辑本阶段已收口；继续做 CSS 拆分或更多胶水压缩前，需要截图基线或更细权限/后台测试。
2. 最后再考虑拆 `.product-library-*` CSS；拆前用 `docs/frontend_asset_map.md` 里的截图基线重新跑一遍。
3. ERP 写入 helper 或更复杂模块拆分前，先补 route/workflow baseline，不要一次抽完整写入链路。

## 不要在本阶段做

- 不要改公开 PDF URL。
- 不要改 `public_product_library_pdf` 的 auth exempt 状态。
- 不要把 route endpoint 改成 `product_library.*`。
- 不要覆盖线上 runtime 里的产品资料库数据库或附件目录。
