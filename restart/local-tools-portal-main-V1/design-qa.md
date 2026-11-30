# 采购合同工作台页面验收 · 2026-11-23

final result: passed

## 对照依据

用户选择蓝白配色、横铺页面、阶段点击过滤与三栏合同详情。源图为 `/Users/jackchen/.codex/generated_images/01a20727-b967-7c12-ba85-070296960e9e/exec-18e337fc-7416-4cc4-b317-66b77fdad781.png`（列表）和 `exec-b9331d12-f5d7-4e4d-a138-43c22e238b93.png`（详情）。两张源图与浏览器实测均为 1672 × 941；CSS viewport 1672 × 941，device scale 1。手机额外检查 390 × 844。

实现证据：[列表](docs/images/purchase-contract-workspace/list.png)、[详情](docs/images/purchase-contract-workspace/detail.png)、[手机](docs/images/purchase-contract-workspace/detail-mobile.png)。均使用隔离开发站与虚拟合同，无真实业务附件。

已把源图和实现并排置于同一输入比较：本地 `output/playwright/pc-workspace/list-comparison.jpg`、`detail-comparison.jpg`；右侧审批区局部比较为 `approval-comparison.jpg`。

## Findings

没有剩余 P0/P1/P2 项。确认以下表面：

- 字体：使用系统中文无衬线字体，金额和标题加重，小字保留可读对比；真实合同沿用原文件字体与排版。原型生成文字不作为业务文书。
- 布局：列表左侧导航、横向阶段条、三列合同卡片；详情左侧队列、中部文件、右侧审批，首屏可见审批按钮。手机改为纵向排列，文档内部可滚动，页面无横向溢出。
- 颜色：蓝色主操作和选中项、浅蓝背景、白色卡片，完成和异常沿用语义色。金额使用明确币种，避免混合货币相加。
- 资产：使用站点现有 ORIENTGROW 品牌 SVG 和现有 Lucide 图标，无重绘品牌或截图充当界面。
- 内容：显示实际状态、权限与处理人。历史合同独立分类；没有伪造通知、分页、版本切换或已付款状态。上传与配置入口保留。

预期差异：真实合同由原有预览接口提供，浏览器 PDF 工具条包含真实缩放、页码和下载，外观与蓝白原型中的自定义工具条不同；不改写合同文件。实际有采购确认、终审、盖章、付款等不同权限，按钮按原权限显示。历史版本与后续处理保留在详情下方。

## 比较历史

初轮发现详情导航占两行，原生 PDF 缩略图挤压合同正文，右栏审批操作位置过低；已合并顶部导航、默认关闭 PDF 缩略图、收紧右栏间距。最终截图重新核对：三栏比例、合同正文和审批操作均可见。列表收紧卡片间距并把搜索并入标题区。

## 验证

- 浏览器实际点击待回签阶段，只出现该阶段合同；左侧合同搜索能筛出对应卡片，清空恢复。
- 合同全文与出运明细通过同一预览框切换。
- 手机页面 document scrollWidth 375、viewport 390，无横向溢出。
- 浏览器控制台无错误或警告。
- 自动化覆盖阶段过滤/分页/权限、内嵌预览、原审批动作及历史合同。

未进行真实业务审批、付款或外部通知发送。PDF 在其他浏览器的工具条外观可能不同。


---

# 以前任务的视觉验收记录（保留）

# Changxiang Q8 2026 frontend design QA

final result: pending final same-viewport Chrome comparison

## Scope

- Target: current formal Changxiang Q8 desktop shell, home dashboard, product
  library, purchase-plan list, and the portal assistant page scroll behavior.
- Formal server boundary: `47.111.187.235` was used only as a read-only visual
  and interaction reference. No request in this QA changed formal-server data.
- Implementation: the local `local-tools-portal` Changxiang mirror and shared
  assistant styles.

## Visual sources

- Exact formal purchase-plan capture:
  `output/changxiang_q8_source/purchase-plan-desktop.png`
- Formal purchase-plan capture with the current advanced-query state:
  `output/changxiang_q8_source/purchase-plan-desktop-current.png`
- Formal home and product-library references: the two current Q8 screenshots
  supplied by the user in this Codex task.
- The later automated home and product source recaptures were not accepted as
  visual sources because the formal session had reached login/loading states.

## Implementation captures

- `output/changxiang_q8_implementation/purchase-plan-desktop.png`
- `output/changxiang_q8_implementation/home-desktop.png`
- `output/changxiang_q8_implementation/product-library-desktop.png`
- Combined source/implementation purchase-plan input:
  `output/changxiang_q8_comparison/purchase-plan-comparison.png`

The implementation captures use a 2048 x 1152 desktop viewport. The formal
purchase-plan source was normalized into the same comparison canvas without
changing its aspect ratio. Data row values differ because the mirror displays
its own current read-only snapshot; layout, density, chrome, and workflows were
the comparison target.

## Comparison history

1. First implementation pass exposed three visible mismatches: the legacy gold
   brand remained, the top bar and page tabs overlapped the workspace, and the
   submenu inherited a full-viewport height.
2. The Q8 shell override was made more specific and the page grid was separated
   into a 49 px command bar, 42 px page-tab bar, and the remaining workspace.
   The 210 px navy sidebar and compact source table density were then verified
   together in the combined comparison input.
3. Product-library verification matched the user-supplied reference structure:
   left directory/search panel, four card columns, image area, item number,
   item name, image count, pagination, and card/table view switching.
4. The page-tab storage namespace was advanced for the Q8 shell so legacy
   mirror tabs do not reappear after the release.

## Browser interaction checks

- Product library:
  - card view opens by default;
  - view control changes cards to table and back;
  - directory search filters the directory labels;
  - category selection filters products and updates pagination.
- Purchase plans:
  - only the active `业务流程 > 采购管理` branch is expanded;
  - advanced query opens and closes;
  - next page shows the second server-backed page, and first page restores;
  - document dates render as `YYYY-MM-DD`.
- Assistant:
  - the page scroll range was non-zero;
  - scrolling reached the document bottom;
  - the transcript and composer remained visible and reachable at the bottom.

## Errors and handling

- Reclaiming the formal Chrome tab occasionally timed out at the debugger
  boundary. QA continued from the already captured exact formal
  purchase-plan image and the user's current formal home/product screenshots.
- No formal-server write was attempted. All UI mutations and tests were limited
  to the local mirror checkout and its isolated local preview.

## 2026-07-29 release-content audit

- The formal checkout `main` and refreshed GitHub `origin/main` both point to
  `b28ad282212ce037aa04cceba3feb4c1f9884c4c`, whose Git tree is
  `6e2fad64af34991519e6fc5691372a3d6fbc6239`.
- The registered `local-tools-portal_final_revise` worktree points to
  `ea5a0f93d1843685defd27a2f7fe78f0bc49a402`. Its commit history is 11 commits
  ahead and 11 commits behind `main`, but its current Git tree is the same
  `6e2fad64af34991519e6fc5691372a3d6fbc6239`. The committed HEAD trees are
  therefore content-identical while not being commit-identical.
- The actual `final_revise` working directory is not content-identical or clean.
  Direct SHA-256 comparison with the authenticated GitHub archive found five
  modified tracked files (`backend_function_matrix.py`,
  `formal_action_evidence.py`, `formal_action_registry.py`, and their two
  affected tests) plus two untracked files
  (`formal_static_frontend_contract.py` and its test). This draft records
  read-only public-bundle route and DataFill dispatch evidence but closes none
  of the 27 action gaps. Its focused 17-test run had one failure because the
  `ApprovalTransfer` expected evidence tuple was not updated. The worktree is
  therefore fail-closed as a release/alignment source.
- The live mirror release is
  `/opt/local-tools-portal.releases/20260729040028-21709`. The service is
  active and enabled; both internal and public `/health` returned `ok=true`.
- The controlled release payload contains 775 files. The normalized payload
  manifest SHA-256 is
  `d80bec1f90b3f0a27bedb5049ab52266c3898a277cad549661caa5c2af159cd5`;
  all 775 live files matched the authenticated GitHub archive and no file was
  missing or different.
- The normalized payload Git-tree SHA-1 is
  `7e679942d8fd68bf15323a3bedac7a62f950bc29`. This intentionally differs from
  the full repository tree because the release policy excludes tracked
  `.idea` metadata.
- The live Q8 shell references
  `20260729-overlay-notice-1`,
  `20260729-q8-purchase-orders-columns-4`, and
  `20260729-q8-purchase-orders-topbar-4`, matching the current source
  contracts.

## 2026-07-29 functional-contract audit

- The machine-readable backend matrix owns all 91 formal Q8 leaves:
  67 modules, 21 analyses, and 3 customize pages. There are no schema-only,
  generic-fallback, or unowned leaves.
- Enabled generic toolbar controls all have an explicit local handler. Unknown
  enabled controls fail closed and are disabled with a visible reason. The
  legacy `data-cx-placeholder-action` attribute name does not by itself mean
  that a control is inert.
- Twenty-seven distinct formal manual actions remain fail closed because their
  source query/permission/state-machine evidence is incomplete:
  Recommendation (4), SendSamples (2), ShipingPlans (2), ApplyForPayments (3),
  ProfitAccounting (1), PurchasePlans (1), PurchaseOrders (2),
  ReceiveSamples (2), Documentary (1), Inspections (1), Declarations (1),
  SupplyInvoices (1), Incomes (1), Payments (2), PaymentOverseas (1),
  PaymentDomestics (1), and ApprovalTransfer (1).
- Six analysis rows intentionally omit detail navigation because no unique
  source detail target is proven: purchase-plan export, salesperson work
  detail, product marketing analysis, purchaser work detail, single-product
  inventory analysis, and all-product inventory analysis.
- `ApprovalTransfer` is the one formal module whose local mutation contract
  remains wholly fail closed: the upstream approval task authorization,
  state machine, transition idempotency, and import-query predicates are not
  yet proven.
- Source Q8 writes remain disabled. Server-persisted mirror-local companion
  functions cover attachment, mark, reminder, transfer, link, send draft, and
  audit state, and do not write the formal Q8 server.
- A separate browser-only degradation remains in generic record details:
  non-dictionary create/save/delete, field overrides, workflow state, subtable
  edits, and column configuration use browser storage. They are not durable
  mirror-server transactions. Dictionary records are the exception and use the
  server-side versioned local ledger. UI wording that says only "saved to the
  local mirror" should not be interpreted as server persistence for those
  browser-only paths.

The final same-viewport Chrome comparison remains pending and is intentionally
not closed by this code/release audit.

## 2026-08-11 purchase-plan advanced-query drawer QA

### Reference and prototype evidence

- Source of truth: the user-provided formal Q8 screenshot at 1365 × 768.
- Isolated local preview: `http://127.0.0.1:18766/changxiang?data_module=PurchasePlans::采购计划`.
- Local capture: `/Users/jackchen/.codex/visualizations/2026/08/11/019fef5d-b8cf-75a3-a20a-e3e3b230e7bf/advanced-query-local-1365x768.png`.
- Controlled viewport: 1365 × 768.
- Measured drawer: x 1006.20, y 54, width 350.80, height 706, right edge 1357, bottom edge 760.

### Comparison and iteration

1. Replaced the centered mirror modal with the formal narrow right-side drawer and dimmed workspace.
2. Rebuilt the visible hierarchy: 高级查询 / 万能查询, 采购计划 / 产品资料 / 采购明细, compact field chips, product conditions, and the persistent 采购计划 accordion.
3. Matched the compact radios, date ranges, scroll region, fixed footer, 8 px right inset, and approximately 25.7% desktop width.
4. The first browser pass exposed wrapped query-mode labels due to a legacy header-button width. The source-only override now uses auto width, a 58 px minimum, and no wrapping.
5. Re-ran at the exact 1365 × 768 reference viewport; the drawer begins at x≈1006 and ends 8 px from the right edge, matching the reference placement and proportion.

### Interaction checks

- Field-group switching: passed.
- Product-field chip deselect/reselect: passed.
- 高级查询 / 万能查询 switching: passed.
- 取消 closes the drawer and the toolbar reopens it: passed.
- Page-level overflow introduced by the drawer: none.
- Formal Q8 remained read-only; no formal query was submitted.

final result: passed

## 2026-08-11 purchase-plan advanced-query completion QA

### Same-input comparison evidence

- Formal source capture: `output/changxiang_q8_source/purchase-plan-desktop-current.png`.
- Updated local capture: `output/changxiang_q8_implementation/advanced-query-ownership-local-1365x768.png`.
- Combined reference/prototype input used for the final visual judgment:
  `output/changxiang_q8_comparison/advanced-query-ownership-comparison.png`.
- The local capture was scaled only for the side-by-side comparison canvas;
  its aspect ratio and visible state were preserved.

### Final visible differences reviewed

1. The source and mirror keep the same narrow right-side drawer, dimmed list,
   compact two-level tabs, scrollable form body, and fixed footer.
2. `产品资料` remains the selected field group and exposes the source-declared
   product keyword fields, 产品组成, 交货日期, and 是否开票 above the persistent
   采购计划 section. The later capture is intentionally scrolled to the
   ownership/state controls so their completed behavior can be inspected.
3. `记录所属` now keeps the source's 不记得 / 部门 / 用户名 layout. 用户名 is
   selectable and accepts values from the complete trusted mirror; 部门 remains
   visibly disabled because the snapshot has no trustworthy department field.
4. The source-visible attachment, reminder, read, mark, and archive states are
   present with matching compact radio rows. These query mirror-local state and
   never write to formal Q8.
5. 万能查询 now enables the footer save/import/export controls. JSON imports are
   size-, module-, field-, operator-, and shape-validated and never auto-run or
   auto-save.

### Browser interaction checks

- Product/main/purchase-detail group switching: passed.
- Username ownership selection and value entry: passed.
- Department fail-closed state: passed.
- Attachment/reminder/read/mark/archive state controls: passed.
- 高级查询/万能查询 mode switching: passed.
- 万能查询 footer save/import/export enablement: passed.
- Browser console errors: 0.
- Formal Q8 remained read-only; no formal query or mutation was submitted.

final result: passed

## 2026-10-29 — 物料 ERP 金蝶列表参考改版

本节独立于上方 Q8 验证记录。结果：本机列表布局及交互检查通过；用户视觉验收和线上发布未进行。

### 参考与范围

- 来源：用户本回合提供的八张金蝶截图（采购订单、采购入库、销售出库、其他入库、BOM、生产任务、生产领料、产品入库）。以浏览器工具栏以下的工作台区域作为比较范围。
- 核对重点：窄深色侧栏、平直页签、紧凑标题/筛选区、右侧新增、表格上方操作栏、单据跨行合并、按单据隔行底色、固定浅黄色合计和分页。
- 实现：采购订单、BOM、生产任务及各出入库分类共用密集列表组件。业务字段来自当前 ERP，不复制金蝶业务数据，不加入尚未实现的付款/税票等按钮。
- 保留六个已有业务导航类别和多标签状态；BOM 以实际成品分组。当前生产任务模型每单一件成品，因此不伪造多行生产任务。
- 本机演示使用独立 `.runtime/erp-v2-review/demo.db`，无真实账套修改、无部署。

### 视觉检查与修正

- 参考截图显示区域约为 2048×944（排除浏览器顶部）；以同尺寸浏览器视口检查桌面工作台，另以 390×844 检查窄屏。最终已撤销临时视口设置。
- P1：原大块新增表单和宽松布局占据列表主体。改为新增弹窗，约 27px 明细行，内部滚动、固定合计/分页。
- P2：侧栏品牌区与标签栏高度不齐、标题和工具栏留白过大。压缩品牌/标签为 38px，侧栏 120px，统一小号字体和边框。
- P2：窄屏 BOM 侧栏挤占表格。改为顶部横向分类区；390px 工作台内内容宽度 292px，scrollWidth=clientWidth，无整页水平溢出，表格自身可滚动。
- P2：测试标记覆盖分页且重复出现在 iframe 内。演示服务仅在工作台顶部显示标记，不进入产品模板。
- 桌面采购工作台 scrollWidth=2048，与视口相等；iframe 宽 1928；表格滚动区高 718、内容高 1270，合计和分页保留在底部。
- 图标使用仓库已有 Ionicons 资源；最终检查加载正常。局部页面字段数量与参考不同，未宣称逐像素复刻。

### 保存的实际预览

- `.runtime/erp-v2-review/kingdee-purchase.png`
- `.runtime/erp-v2-review/kingdee-bom.png`
- `.runtime/erp-v2-review/kingdee-other-receipt.png`
- `.runtime/erp-v2-review/kingdee-production-task.png`
- `.runtime/erp-v2-review/kingdee-bom-mobile.png`

### 交互与数据验证

- 新增弹窗打开/返回、整单选择、工具栏审核/反审核均在测试采购单上完成；反审核后数据库状态为未审核、revision=2。
- 本页导出文件 `~/Downloads/采购订单列表-本页.csv` 实际存在：46 行、15 列，每行列数一致，合并单号/日期等重复填入各行；单价小数保留。后续 IAB 下载事件等待超时，未据此否定已落盘文件，也未报告该事件通过。
- BOM 分类查找隐藏不匹配项，清空恢复；多个页面以独立页签打开并可返回。
- ERP 定向 74 项测试全部通过（2.301s），覆盖整单搜索/分页、单位及币种分别合计、精确小数、分类过滤、权限及原有业务动作；JS 语法检查通过。
- 工具站 ERP 原入口基线 1 项通过（3.966s）；不代表全站其他模块回归完成。


### 销售列表与详情补充检查

- 销售列表采用相同紧凑工具栏、合并单据列、明细网格、固定合计和分页；桌面 2048×944 及窄屏 390×844 检查通过。桌面 iframe 宽度 1928，窄屏内容宽度 292，均 scrollWidth=clientWidth；表格独立横向滚动。临时视口已恢复。
- 用 DEMO-2026-030 查询命中 1 张合同、2 行，数量合计 260，金额 325 RMB；清空恢复 32 张合同、64 行。选择整单后审核可用、反审核不可用，与未审核状态相符。
- 保存无效数量后，原备注和无效输入仍在；未保存标签标记保留，审核及打印禁用，关闭标签弹出保留提示。继续编辑后修正数量可正常保存并清除未保存标记。仅演示数据库写入。
- 详情 390×844 检查无整页水平溢出。证据：`.runtime/erp-v2-review/kingdee-sales.png`、`kingdee-sales-mobile.png`、`sales-error-retained.png`、`sales-detail-mobile.png`。
- ERP 定向最新 77 项通过（2.324s），新增整单分页及超长合同、保存失败完整保留、版本冲突和已审核只读验证；两个编辑保护脚本语法检查通过。未做线上部署或用户验收。


## 2026-10-29 ERP 单据详情参考检查

参考：用户提供的金蝶列表截图，以及登录态金蝶采购订单、采购入库、销售出库、产品入库、生产领料、BOM、生产任务实际详情；销售订单参考空白新增表单。全部只读导航，没有保存金蝶数据。

实现：六类本地详情（销售、采购、出入库、BOM、生产任务、盘点）采用紧凑顶部保存/审核/打印、白色方形分区、多列下划线字段、32px 明细行、表内滚动和浅黄色合计。保留不同单据的业务字段，采购条款、生产关联单据及历史记录在下方。销售、出入库和盘点草稿取消重复明细展示。

验证：
- DEMO-2026-030 销售草稿备注修改后顶部保存成功，2 行/325 RMB 保持；未保存时审核禁用。DEMO-CONTRACT-002 采购顶部保存后金额 830 USD 保持。
- DEMO-其他入库-001 与盘点演示单顶部保存成功，数量未改，仍为草稿；入库未过账。已审核销售 DEMO-MANUAL-001、BOM 及已取消任务只读页面检查正常。
- 390×844 下销售详情无整页水平溢出：iframe 内容宽度/滚动宽度 292/292；明细容器 272/1040，横向滚动限于表内。检查后恢复视口。
- ERP 定向测试 77 项通过（2.395s）；后续仅 CSS 列宽/行距优化，桌面复查通过。

参考截图存于私有 .runtime/erp-v2-review/kingdee-details/，本地最终截图 .runtime/erp-v2-review/detail-sales-20261029.png。预览停在销售订单详情，未部署，用户视觉验收及完整 ERP 业务验收仍待完成。


## 2026-10-29 基础资料与系统设置

参考已查看的金蝶详情，统一基础资料顶部保存栏、紧凑下划线字段与折叠历史；基础资料列表使用密集表格和新增弹窗。岗位权限、打印设置、日志保持独立页签及同一白色分区风格。

浏览器验证范围：私有虚构数据库新增重复编码错误保留、修正保存、详情备注顶栏保存回读；空角色矩阵（无成员无权限）；打印设置字段及顶栏按钮；94 条日志第 2 页及销售单号筛选 2 条。390×844 日志主区域无整页横向溢出，新增弹窗字段及保存可见；恢复默认视口。桌面截图：`.runtime/erp-v2-review/master-detail-20261029.png`。

80 项 ERP 测试通过；无正式数据写入、无部署、尚待用户视觉验收，不能据此声明整个 ERP 已完成。

### 2026-10-29 即时库存与盘点列表
- 库存：延续金蝶参考的紧凑查询栏、全宽明细、浅黄合计及底部分页；支持仓库、商品和可用状态过滤，数量按单位汇总。
- 盘点：整张单据合并行、账面/实盘/差额并列；专用新增弹窗移除采购/销售/生产来源字段；详情仍使用已完成的顶部操作栏布局。
- 浏览器验证：本机虚构数据；商品筛选与合计一致，盘点选择切换按钮状态、打开新增、关闭后进入详情均正常。390×844 主区域292/292，无外层横向溢出，已恢复视口。
- 截图：`.runtime/erp-v2-review/stock-grid-20261029.png`。本地验证，未发布。

### 2026-10-29 新增单据表单
- 采购、出入库、盘点采用同一紧凑表头与明细网格；来源字段按业务类型显示，错误提示位于表头上方，保留所有提交内容。
- 实际浏览器验证采购错误恢复后保存 2 行、227.00 USD，盘点错误恢复后保存实盘 0；均为私有演示数据与未审核草稿。
- 修复克隆新增行携带已选商品，重新提交报错页面后增加一行，商品及数字均为空。
- 390×844 下弹窗宽度/滚动宽度 272/272；表格容器 238/764，内部滚动。视口已恢复。
- 85 项 ERP 测试通过，JS 语法检查及上述浏览器回归通过。截图 `.runtime/erp-v2-review/create-error-retained-20261029.png`、`create-error-mobile-20261029.png`；未发布，完整目标待办见进度文档。

### 2026-10-29 采购详情编辑保护
- 延续金蝶详情的顶部动作、紧凑表头、明细网格和浅黄金额区；错误原页提示，保留表头、合同条款、原明细与新增行。
- 浏览器验证未保存时审核/打印禁用、关闭页签提醒，错误修正后 3 行合计 252.50 USD，条款回读一致；仅私有演示草稿。
- 390×844 主区域宽度/滚动宽度 292/292，恢复默认视口。截图 `.runtime/erp-v2-review/purchase-detail-saved-20261029.png`，错误证据 `purchase-detail-error-20261029.png`。
- 87 项 ERP 测试和 JS 语法检查通过，未部署；整体业务验收及剩余页面待办仍保留。

## 2026-10-29 ERP 生产新增表单

本轮范围为 BOM / 生产任务新增入口，延续已经实查的金蝶详情表头、明细区和紧凑业务字段组织，不作金蝶新增弹窗像素一致性声明。

- 桌面 1280×720：表头字段分列、BOM 原料与单位/每件用量/移除明确分区，底部增加明细和保存可用。保存失败显示行内错误，原输入与来源选择保留；修正保存后回到列表。
- 窄屏 390×844：表头单列，表格在自身区域横向滚动，保存按钮可见；测试后恢复默认桌面尺寸。
- 浏览器验证：新增和移除行；BOM 非数字用量失败后改为 2.75 保存；任务超量失败后改为 2 保存。演示记录均未审核。控制台无 JavaScript 错误。ERP 93 项测试通过。
- 证据：`.runtime/erp-v2-review/bom-create-desktop-20261029.png`、`task-create-error-20261029.png`、`bom-create-mobile-20261029.png`、`task-create-mobile-20261029.png`。
- 本轮未发现阻断问题。用户视觉验收、全链路业务验收及其余打印/基础资料待办仍保留，未发布。

本轮生产新增表单 QA final result: passed


## 2026-10-29 结构化基础资料详情验证

范围：沿用前轮金蝶参考的紧凑详情样式，补齐五类基础资料字段；未声称逐像素复制金蝶基础资料页。

- 供应商详情顶部保存、四列表头、下划线字段、折叠修改记录在默认 1280×720 下通过；新增与修改后回读供应商条款正确。
- 职员新增部门选择由刚建立的演示部门提供，保存后的列表按编码+名称显示关联。
- 390×844 下供应商字段为单列，内容及滚动宽度 292/292，表单可纵向滚动，视口已恢复。
- 私有截图：`.runtime/erp-v2-review/supplier-structured-detail-20261029.png`、`supplier-structured-mobile-20261029.png`。
- 96 项定向测试及另增 1 项旧结构迁移测试通过。控制台出现一条无来源 MutationObserver 错误，ERP 三个页面脚本不包含该 API，业务保存与回读未受影响；保留未归因记录。
- 本机演示范围通过；尚未统一用户业务验收，未部署。单据基础资料选择/带入继续待办。


## 2026-10-29 采购供应商选择与详情验证

- 延续金蝶参考的顶部操作栏、紧凑分区表头、下划线字段与明细网格，供应商资料选择与本单联系人/结算约定放在同一编辑流程中。
- 私有演示验证：选择资料自动带入；数量错误后供应商与手改条款保留；修正保存后详情回读一致；切换手工填写清空关联字段；编辑时审核禁用，保存后恢复。未执行审核。
- 1280×720 桌面与 390×844 手机截图检查通过，窄屏表头单列，内容宽度/滚动宽度 292/292，明细内部横向滚动。已恢复默认视口。
- 截图 `.runtime/erp-v2-review/purchase-supplier-detail-20261029.png`、`purchase-supplier-mobile-20261029.png`。101 项 ERP 测试、JS 语法及限定 diff 检查通过。
- 本轮本地检查通过；未发布，整体业务和用户视觉验收待完成。


## 2026-10-29 缺料采购与生成后的详情验证

- 延续金蝶参考的顶部操作、紧凑表头、密集明细和分区式详情。供应商带入、错误恢复及重新计算在同一表单完成，生成后进入采购详情。
- 私有演示浏览器验证非数字数量报错保留、修正及重算保留本单条款、生成一张未审核采购单并回读金额 10.00 人民币与任务来源。未审核采购、未写正式数据。
- 默认桌面 1280×720 与手机 390×844 检查：手机内容宽度/滚动宽度 292/292，明细内部横向滚动 276/1304，按钮可见，表头单列；已恢复视口。
- 截图 .runtime/erp-v2-review/shortage-purchase-desktop-20261029.png、shortage-purchase-mobile-20261029.png、shortage-purchase-saved-20261029.png。
- ERP 105 项全套通过；新增来源反审核恢复分支后，缺料表单 5 项通过（当前总数 106，未重复整套）。本轮本地检查通过，未发布，统一用户验收待完成。


## 2026-10-29 采购导入与详情衔接（本地）
- 三阶段导入页采用详情页相同的顶部操作栏、紧凑数据网格、浅黄汇总条；供应商与错误表按内容高度显示。
- 本机演示验证 3 行文件：1 张订单成功、1 张名称不符订单跳过；成功单号打开独立详情页签，2 行商品、23.50 人民币、供应商及 45 天条款回读一致。
- 1280×720 桌面和 390×844 手机检查通过，手机外层宽度/滚动宽度 292/292，宽表内部滚动。截图位于 .runtime/erp-v2-review/purchase-import-{preview,mobile,result,detail}-20261029.png。
- ERP 111 项测试通过；尚未部署或完成统一用户验收。


## 2026-10-29 采购币别关联与表头密度（本地）
- 参考 .runtime/erp-v2-review/kingdee-details/purchase.png：顶部操作、分区基本信息和密集明细；本轮收紧采购表头行距，两个辅助提示同行显示。
- 演示订单 USD 选择、保存回读通过；币别输入锁定标准编码，修改未保存时审核禁用。金额不自动换算提示可见。数据仅来自私有演示库。
- 桌面 1280×720 与手机 390×844 视觉检查通过；手机主体宽度/滚动宽度 292/292，表格容器 272/1311，表头单列，视口已恢复。
- 截图 .runtime/erp-v2-review/purchase-currency-detail-20261029.png、purchase-currency-mobile-20261029.png；ERP 全套 118 项测试通过。未部署，统一用户验收尚未完成。

## 2026-10-29 销售新增和详情币别（本地）
- 新增页统一顶部保存/返回操作、分区表头和密集商品表；详情保留浅黄金额汇总，货币资料名称和符号可见。
- 演示 USD 订单保存、未保存审核保护、打印预览回读通过，120 × 3.25 = 390.00 USD。
- 桌面 1280×720 和手机 390×844 检查通过；手机主体 277/277、表格 257/1040，表内滚动，视口已恢复。截图 sales-currency-{detail,mobile}-20261029.png 位于 .runtime/erp-v2-review/。
- ERP 124 项测试通过。仅本地验证，未部署，统一业务验收仍待完成。


## 2026-10-29 销售人员资料与表头密度（本地）
- 对照已采集金蝶销售详情 sales-order.png：顶部动作、紧凑下划线字段、整行备注、密集商品明细。本地销售基本信息改为桌面两行，备注放在整行区域。
- 私有演示验证业务员带入部门、部门冲突提示并保留输入、修正保存、未保存审核保护，以及打印快照回读；金额保持 390.00 USD。
- 1280×720 桌面与 390×844 手机实际截图检查通过。手机主体 277/277，明细 257/1040，仅表内滚动；默认视口已恢复。
- 截图 .runtime/erp-v2-review/sales-people-detail-20261029.png、sales-people-mobile-20261029.png。ERP 全套 129 项通过，布局微调后相关 11 项再次通过。尚未部署或完成统一用户业务验收。


## 2026-10-29 采购合同打印分页（本地）
- 采购合同改为 12 列，税率逐行列示，人民币大写与原币合计并列；跨页表头及页脚完整。横向版式收紧后，两行测试合同一页显示全部条款和签章。
- 六份独立 WeasyPrint PDF 已做文字完整性和页面边界核对，并检查各页缩略图、关键页原尺寸。2 行 A4 纵/横均 1 页、三等分 3 页；60 行 A4 纵/横均 5 页、三等分 13 页。三等分合同允许自然多页，不裁切内容。
- 文件和页面 PNG 位于 `.runtime/erp-v2-review/contract-pdf/`，含 `report.json`。仅离线渲染验证；Chrome 保存 PDF 未完成，实物出纸未验收。
- ERP 全套 131 项通过，版式微调后相关 5 项再次通过。本轮未部署，整体业务验收仍待完成。

### 2026-10-29 通用业务打印复核
- 补足出入库源单、生产任务交付信息；统一紧凑抬头、数值右对齐、按单位合计、重复单据标识和页码。保留已存用料需求及原金额算法。
- 134 项 ERP 测试通过。七组虚构样例三种纸张共 21 份 WeasyPrint PDF：逐行唯一、页码、跨页标识、签收区及页内边界通过。长单全部缩略图及任务/销售关键页检查正常；IAB 任务 HTML 预览正常。
- 样张、PNG 和报告在 `.runtime/erp-v2-review/business-print/`。仅本地验证；Chrome 实际打印、逐页小计、完整业务及用户验收尚未完成，未发布。


## 2026-10-29 下推详情表单与完成状态回读
- 下推开单统一顶部动作、来源返回、基本信息、紧凑网格及合计提示，与已改版的单据详情保持一致。错误在页面内显示，输入保留，标签继续标识未保存。
- 浏览器完成虚构销售到盘点链路；销售详情回读已出库 3、待出库 0。任务缺料入口回读未领需求 0、建议采购 0；已全部安排的销售下推页显示完成提示。
- 桌面 1280×720 与手机 390×844 检查；手机主体 292/292、表格 276/870，仅明细内部滚动。截图 .runtime/erp-v2-review/source-error-retention-desktop-20261029.png、source-error-retention-mobile-20261029.png、e2e-sales-completed-20261029.png。
- 137 项 ERP 测试通过；只涉及本机虚构演示账套，未部署或完成用户验收。

### ERP 商品单位详情 · 2026-10-29

- 新增及商品详情统一计量单位选择和带入，已保存单位保留历史名称，手工模式可继续维护未使用商品。
- 本地 demo 浏览器验证选择→保存→独立详情回读、未保存时禁用停用；桌面 1280×720 与手机 390×844 正文 292/292 无横向溢出，视口已恢复。
- 证据：`.runtime/erp-v2-review/product-unit-detail-20261029.png`、`product-unit-mobile-20261029.png`。全套 142 项测试通过；未部署、未操作正式业务数据。


### ERP 采购详情人员选择 · 2026-10-29

- 采购新增/详情/缺料生成共用业务部门、业务员下拉及错误反馈，选择职员可带入部门；未保存时审核和打印遵循现有保护。保存的人员信息同时进入采购合同预览。
- 本机采购 18 浏览器验证自动带入、冲突提示、修正保存及打印回读。桌面 1280×720 和手机 390×844 检查通过，手机正文 292/292，视口已复原。
- 证据：.runtime/erp-v2-review/purchase-people-detail-20261029.png、purchase-people-print-20261029.png、purchase-people-mobile-20261029.png；147 项 ERP 测试通过。仅虚构演示数据，未部署，未声称用户验收或实体打印通过。
