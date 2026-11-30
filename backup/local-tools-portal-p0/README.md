# 阿拉秀智能工作台

两人协作：首次共同版本为 `collaboration-baseline-20261123`，开发分工、代码核对和取用方式见[共同起点说明](docs/collaboration_baseline_20261123.md)。

新同事接入：参照[开发环境与协作流程](docs/developer_onboarding.md)，使用独立开发入口；权限保护状态以该说明和 GitHub 在线设置为准。

2026-11-19：全站检查及当前线上版本见 [检查报告](docs/site_audit_20261119.md)。下列日期段落记录当时发布情况，不作为当前部署版本依据。

2026-11-13：采购合同全流程已发布，入口「采购 → 采购合同审批」，支持回签、出货、分次付款及财务手动结清。当前版本 `20261113164740-1`，管理员可补办全部历史基线并分页查看全员合同进度；真实印章、邮件及钉钉配置仍待补齐。[上线记录与配置说明](docs/purchase_contracts.md)。

2026-11-04：产品项目工作流已发布，入口「首页 → 其他 → 产品项目工作流」。[上线记录](docs/product_workflow_release_20261104.md)。

一个用 Flask 搭建的公司内部工具平台，把 Excel、PDF、Word、AI 和一批本地业务脚本封装成浏览器里可使用的网页工具。项目既可以在本机局域网运行，也可以部署到阿里云 ECS 这类 Linux 服务器长期运行。

## 当前能力总览

- 登录后的统一工具目录：首页、部门页、全站搜索、置顶、最近使用、按部门推荐。
- 正式网页工具：46 个，覆盖通用 AI、营销、采购、财务、质检、设计、共享文件库和其他通用工具；目录事实源是 `catalog/official_tools.py`。
- 共享脚本 Manifest：17 个获批脚本，其中 11 个作为独立脚本工具显示，3 个已被正式工具接管，3 个工资拆分脚本作为工资核算内部流程隐藏。脚本只有在 `tool_library/script_registry.json` 显式登记且哈希、依赖闭包校验通过后才能执行。
- 文件处理闭环：上传原件、运行工具、下载 Excel / PDF / DOCX / ZIP 结果，并把上传和生成文件归档到 runtime。
- 个人工作台：我的置顶、最近使用、最近上传、最近生成文件、AI 记录。
- 管理员后台：账号、部门、岗位、钉钉联系方式、产品资料库维护权限、重点功能授权、上传记录、生成文件记录、AI 记录、工具用量、Action 产品研究网站浏览量、失败记录、存储状态、工具治理；网站浏览量仅管理员可见，按天匿名去重且不保存原始 IP 或完整 User-Agent，存储页则区分整块系统盘、工作台 runtime、备份、发布临时文件、代码和日志，且只读、不自动清理。
- AI 能力：自由聊天、外贸客户画像与邮件序列草稿、外贸邮件回复、付款截图识别、Checklist / Specification 草稿、包装设计稿 AI 审核。
- 业务系统能力：AI 外贸开发、柬埔寨物料 ERP、畅想历史数据查询、产品资料库、产品定义 Brainstorm、包装设计稿确认流。

## 正式网页工具

### 通用

产品项目工作流 `/product-workflow` 支持跨部门步骤、验收、返工批次和版本化模板；2026-11-04 发布记录见上方链接，实际通知启用状态以当前配置为准。

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| AI 问答助手 | 预览 | 自由聊天、写作、解释、翻译、整理思路；配置 AI API 后调用外部模型，未配置时不能执行模型回复。 |

### 营销

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 外贸邮件回复 Agent | 已上线 | 粘贴客户来信和补充要求，生成可复制的外贸邮件主题、正文和待确认项。 |
| AI 外贸开发 | 初版 | 建立国家活动，沉淀企业、联系人和来源证据，按 100 分模型筛选客户，只使用已审核产品生成 0/3/7/14 邮件草稿并跟进询盘 CRM；真实搜索和自动发送默认关闭。 |
| Ecosurety 组件填报导出 | 初版 | 把 Ecosurety 组件上传表拆成可分配填写的中英文问卷，填写完成后导出可上传 CSV。 |
| 畅想销售合同导入 | 初版 | 自动识别 Vendor Purchase Orders 或 Target Lynx 新订单，生成待填写销售合同编号的 Excel；Target 原单会把缺失的 KMART/VPC 对照自动补充到维护表，已有不同关系不覆盖；补完合同编号后再次上传，源表 VPC 编号优先，未匹配产品保留 KMART 单编号。 |
| 客户信息维护 | 初版 | 按客户匹配键维护客户编号和联系人，支持增量上传、覆盖预览、冲突拦截和旧版本备份。 |
| Target 编号维护 | 初版 | 按 KMART_KEYCODE 维护 TARGET_KEYCODE，支持增量上传、覆盖预览、冲突拦截和旧版本备份。 |

### 采购

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 进仓数据生成 | 已上线 | 上传 Kmart / Target 总数据表生成进仓数据；再上传补好 TLP 的表，批量生成进仓单、PDF 和装车明细。 |
| 采购合同审批 | 已上线 | 个人待办、批量合同、共享供应商资料、两级审批、全量出运附件、配置后盖章发件、回签、出货、分次付款与财务结清；付款独立于物料 ERP，不执行银行转账。 |
| 供应商简称维护 | 已上线 | 在网页维护供应商全称和简称，供进仓数据生成直接读取；可下载维护表备份。 |
| 生产任务单补供应商地址 | 初版 | 上传固定格式的生产任务单，按用料明细中的供应商匹配地址库并补齐供应商地址列。 |
| 付款清单图片识别 | 初版 | 输入月份并上传付款、物流、订单截图，OCR + AI 整理成付款清单 Excel。 |
| 采购计划备注补品名 | 初版 | 上传采购计划，只在备注里的 KC / keycode 后补中文品名，保留原文件结构和格式。 |
| 标贴拆分 | 已上线 | 上传标贴 PDF，按指定 keycode / CPID 导出，或一键拆分全部款号；支持产品资料映射中文品名。 |
| 唛头生成 | 已上线 | 普通唛头和柬埔寨唛头共用页面，按 Kmart / Target / AU / NZ 模板批量生成唛头 Excel 或 ZIP。 |
| 柬埔寨唛头生成 | 已上线 | 单独入口，沿用 CambodiaMarkApp 固定列结构，按 AU / NZ 模板生成柬埔寨唛头。 |
| 柬埔寨圣诞唛头生成 | 已上线 | 圣诞节产品单独入口，上传新版 `2026年度圣诞节订单汇总` 的 `汇总` 表后按 AU / NZ / Target 模板生成唛头，支持净重、毛重、长宽高字段，并按 keycode 填入固定红色行内容。 |
| 040 部门圣诞唛头 | 初版 | 独立处理 2026 Home 040 部门圣诞产品，按 AU / NZ / TG 三套模板生成，标题栏固定保持 `CHRISTMAS HOME`。 |
| BTS唛头 | 已上线 | 沿用原有订单汇总，仅处理备注含 BTS 的订单，生成 BACK TO SCHOOL HOME 黄色标题条正侧唛，保留打印版式及右侧紫色黄条高度说明，移除旧订单。 |
| 柬埔寨物料 ERP | 预览 | 管理物料、单位、供应商、BOM、采购入库、销售订单、自动扣料出库和手工出库；支持模板下载和 CSV 导出。 |
| 出货明细按供应商拆分 | 初版 | 上传年度出货明细，按供应商列拆成多个 Excel，空供应商和 N/A 不生成，文件名自动插入供应商名称。 |

### 财务

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 海关单汇总 | 已上线 | 上传一批海关单 PDF，输出包含“汇总 / 品名汇总”两个 Sheet 的 Excel。 |
| 国内发票汇总 | 已上线 | 上传国内发票 PDF，输出包含“发票汇总 / 项目明细 / 统计”三个 Sheet 的 Excel。 |
| PDF 转 Excel | 初版 | 上传一个或一批 PDF，按原 PDF 的文字和表格线生成可编辑 Excel；批量时一份 PDF 对应一份同名 Excel。 |
| Excel 表头合并 | 初版 | 上传一批同类 Excel，按表头名称自动对齐合并，保留主要格式、合并单元格并追加来源列。 |

### 数据

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 畅想历史数据 | 保留 | 保留历史导出数据库供查询和包装审稿；镜像系统、复刻工作流与同步已退役。 |
| 商品导入转换 | 初版 | 上传最新金蝶完整商品列表作为当前商品库；BOM 中只填写类别前缀的新材料会续五位编号。300D 印花 P 行按材料用量对应 A 类面料，并在物料描述追加 A 编号；输出补齐编号的完整 BOM 与仅新增商品的金蝶导入模板。 |

### 质检

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 验货更新核对 | 已上线 | 上传老采购计划和新采购计划，在网页列出新增、删除、关键内容改动和涉及交期。 |
| 验货申请合并 | 初版 | 上传多份或一个文件夹的验货申请 Excel，按表头对齐后合并成一份总表，并在结果里列出跳过原因。 |
| Excel 邮件压缩 | 初版 | 识别 Excel 中占空间过大的内嵌图片，按 5 / 8 MB 目标压缩；成功文件严格不超过 8 MB，并显示压缩前后大小和节省比例。 |
| 抽查报告填表 | 初版 | 上传一批 QCR PDF，使用网站保存的抽查报告底版自动填写 Summary 的 A-N 列。 |
| 验货员编号维护 | 初版 | 维护验货员识别名、Excel 显示名和证书编号，供抽查报告填表使用。 |
| Checklist / 规格书 AI 生成 | 初版 | 上传产品资料、买手要求、旧规格书、参考表和图片，按现有模板风格生成 Checklist / GM Product Specification 草稿。 |
| 英文 PDF 翻译 | 初版 | 上传英文 PDF，补充术语和用途要求，按原文位置回填中文并通过持久任务进度下载中文 PDF。 |

### 设计

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 产品定义 Brainstorm | 初版 | 围绕产品方向、核心词、参考资料和输出模板做产品定义头脑风暴，支持锁定关键词和生成结构化方案。 |
| 产品资料库 | 初版 | 维护产品 keycode、中英文品名、图片、3D 图和原始资料导入批次；支持图库、列表、附件下载、公共 PDF 和二维码 PDF。 |
| 包装设计稿确认 | 初版 | 内部包装设计稿审批台：上传 PDF 或可预览 AI 文件，指定审核同事，留言、圈点、回复、确认、归档、恢复、删除，并可触发 AI 审核和钉钉通知。 |

### 其他

| 工具 | 状态 | 功能 |
| --- | --- | --- |
| 转纸格 | 已上线 | 上传原始纸格 `.xlsx`，删除首列和无效空行，将主料损耗统一为 5%，重算主料用量、装箱单价/小计与制作成本，并用带 `¥` 符号的人民币货币格式输出。 |
| 公式简略版 | 已上线 | 上传已完成的报价公式模板，去除辅助计算列和未填写主料行，输出主料分组、配件、装箱和成本汇总均使用简洁公式的报价主表。 |

## 独立脚本工具

这些工具来自 `tool_library/scripts`，由 `script_catalog.py` 自动扫描，并通过 `script_adapters.py` 转成网页表单。

| 部门 | 工具 | 功能 |
| --- | --- | --- |
| 数据 | BOM 转换 | 上传 BOM 文件，生成可导入金蝶的模板 Excel。 |
| 数据 | 订单导入 | 上传订单源文件，生成金蝶订单导入结果。 |
| 数据 | 订单更新详细核对 | 上传订单源文件，按显式依赖调用订单导入逻辑并生成更完整的更新核对结果。 |
| 数据 | 工资核算 | 上传工序、绩效工资配置、生产报表，先三方核对；未匹配工序可在网页临时补工价，再按员工分别工资，最后生成双栏总表。 |
| 财务 | 请假精简明细 | 上传请假导出 Excel，保留原始明细并新增“精简明细”工作表，自动排除撤销或拒绝记录。 |
| 营销 | KMART 订单核对 | 上传 PO 报表和采购计划，生成 KMART 核对结果。 |
| 营销 | Target 订单核对 | 上传 Lynx / PO 提取表和采购合同，生成 Target 核对结果。 |
| 采购 | 订单更新（快速版） | 上传采购计划和出货明细，按采购员或厂商筛选，生成订单更新结果。 |
| 采购 | Kmart / Target 雅森表 | 上传 Kmart 和 Target 总数据表，自动合并雅森供应商数据并生成雅森表。 |
| 质检 | 规格书图片插入 | 上传 1 个规格书 Excel 和 5 张产品图，自动识别视图并生成带图规格书。 |

已接入正式工具的脚本：`海关单汇总.py`、`国内发票汇总.py`、`质检/验货更新核对.py`。

作为工资核算内部步骤隐藏的脚本：`员工报表简化格式`、`员工报表分组核算工资`、`工资表双栏合并`。

## 账号、权限和后台

- 第一次启动且没有用户时，会进入 `/setup-admin` 创建管理员。
- 除 `/login`、`/logout`、`/setup-admin`、`/health`、静态资源和产品资料库公共 PDF 外，当前浏览器页面默认要求登录；畅想推送接口不使用浏览器 session，但必须通过独立机器凭据鉴权。
- 普通用户会话默认 7 天，管理员会话默认 365 天。
- `account_type` 与 `role` 分开管理：账号类型分为内部账号 `internal` 和游客账号 `guest`，角色仍为管理员 `admin` 或普通用户 `user`；游客账号只能使用普通用户角色，既有账号和旧数据库记录默认按内部账号兼容，不受游客有效期和工具白名单限制。
- 管理员创建或编辑游客账号时，必须按 Asia/Shanghai（上海时间）设置未来到期时间，并从当前正式工具和获批脚本中勾选至少一个固定可用工具。游客白名单同时控制目录展示和服务端请求；未明确归属到获授权工具的页面、运行、API、下载或直接 URL 默认拒绝，不能通过手工输入地址绕过首页。
- 游客有效期在每次请求重新读取账号时校验；达到到期时间、账号停用或账号记录无效后，现有登录态不能继续使用。工具白名单只增加游客边界，不替代产品资料库维护权、柬埔寨物料 ERP / 畅想历史资料读取授权、文件 owner 和业务对象权限，这些条件仍需同时满足。
- 管理员后台路径由 `PORTAL_SECRET_KEY`、公司名和端口生成，不写死在 README 里。
- 管理员可维护用户角色、部门、岗位、钉钉手机号、钉钉 userid、账号启停、产品资料库编辑权限、柬埔寨物料 ERP / 畅想历史资料读取授权。
- 工具治理只影响展示层：显示名、摘要、部门、首页推荐、隐藏状态和排序，不改变 Python 处理逻辑。
- 游客账号功能已于 2026-08-26 通过不可变 release 流程上线；生产启动会自动把既有账号兼容迁移为内部账号，并新增游客到期时间和固定工具授权结构。发布后需同时以数据库迁移、连续健康门禁、匿名登录保护和生产版本游客专项回归作为现场验收；当前尚未创建实际游客账号，必须由管理员按到期时间和工具清单创建后才会开放使用。

## Runtime 数据

默认本地 runtime：

```text
.runtime
```

推荐线上 runtime：

```text
/var/lib/local-tools-portal
```

重要分区：

- `auth/users.db`：用户、角色、密码哈希。
- `auth/analytics.db`：上传、生成文件、工具运行、AI 记录。
- `auth/uploaded_files/`：上传原件归档。
- `auth/generated_files/`：生成结果归档。
- `assistant_sessions/`、`sales_email_agent_sessions/`：AI 对话状态。
- `ai_sales_development/`：外贸活动、企业/联系人、证据、评分、审核产品、邮件草稿、停止名单、CRM 和审计数据库。
- `purchase_inbound/`：供应商简称、进仓模板、装车明细模板、进仓单模板。
- `changxiang_sales_import/`：畅想销售合同导入的客户信息维护表、Target 编号维护表和覆盖前版本备份。
- `label_splitter/`、`label_split_jobs/`：产品资料映射和标贴拆分任务缓存。
- `translation_jobs/`：英文 PDF 翻译任务缓存。
- `checklist_spec_jobs/`、`checklist_spec_template_learning/`：Checklist / Specification 生成任务和模板学习库。
- `inspection_spot_report/`：抽查报告模板、验货员维护表和生成结果。
- `salary_reconcile_jobs/`：工资核算任务、状态和网页编辑缓存。
- `materials_erp/`：柬埔寨物料 ERP 数据库。
- `product_library/`：产品资料库数据库、附件、原始资料收件箱。
- `packaging_approval/`：包装确认数据库、设计稿、附件、预览图、AI 参考表、钉钉通知日志。
- `changxiang_mirror/`：历史导出数据库、数据快照、图片与附件；保留原路径，禁止删除。
- `mark_tools/`：唛头模板 runtime 副本。

`tool_library/data` 里放的是种子模板。线上真实持久数据优先看 runtime，不要用种子模板覆盖真实数据。

## 基础环境变量

- `PORTAL_COMPANY_NAME`：站点公司名，默认 `阿拉秀智能工作台`。
- `PORTAL_TITLE`：站点副标题，可为空。
- `PORTAL_HOST`：Flask 本地监听地址，默认 `0.0.0.0`。
- `PORTAL_PORT`：Flask 本地端口，默认 `8765`。
- `PORTAL_DEBUG`：是否开启 Flask debug，默认关闭。
- `PORTAL_SECRET_KEY`：登录会话和管理员后台路径生成所需密钥，线上必须换成随机长字符串。
- `PORTAL_PUBLIC_BASE_URL`：公网访问地址，例如 `https://tools.example.com`。
- `PORTAL_PUBLIC_ACCESS_URLS`：额外允许展示的公网入口，逗号分隔。
- `PORTAL_TRUST_PROXY`：放在 Nginx / 反向代理后面时设为 `true`；正式站启用个人邮箱时这是强制部署契约。
- `PORTAL_MAX_CONTENT_LENGTH_MB`：上传体积上限，默认 `2048`。
- `PORTAL_RUNTIME_DIR`：runtime 根目录；线上建议设为 `/var/lib/local-tools-portal`。

## AI 和外部服务配置

AI 配置优先从环境变量读取：

- `OPENAI_API_KEY` 或 `PORTAL_OPENAI_API_KEY`
- `OPENAI_BASE_URL` 或 `PORTAL_OPENAI_BASE_URL`
- `OPENAI_MODEL` 或 `PORTAL_OPENAI_MODEL`

默认兼容 OpenAI SDK 的 DeepSeek 配置：

```text
OPENAI_BASE_URL=https://api.deepseek.com
OPENAI_MODEL=deepseek-v4-pro
```

产品匹配按用户 2026-09-14 的明确要求，全部在对话框中由用户手动选择和确认。工具站不接入 DeepSeek 或其他模型进行产品匹配，不新增或启用视觉/向量索引、评分、自动推荐、匹配 worker 或同类自动化。现有普通产品检索和资料读取可用于对照；未配置的匹配模型及关闭的 worker 属于预期状态，不作为需要修复的故障。

`PRODUCT_MATCHER_API_TOKEN` 仅用于已有产品、候选素材及其图片的只读资料接口，至少 32 个字符；生产接口必须使用 HTTPS。具体规则见 `PROJECT_CONTEXT.md` 的产品匹配使用边界和本机 `trend-product-matcher` skill。

包装设计稿确认的钉钉通知配置：

- `PORTAL_DINGTALK_BOT_ENABLED`
- `PORTAL_DINGTALK_BOT_WEBHOOK`
- `PORTAL_DINGTALK_BOT_SECRET`
- `PORTAL_DINGTALK_BOT_AT_ALL`
- `PORTAL_DINGTALK_BOT_TIMEOUT_SECONDS`

工具使用看板的钉钉推送配置。这个机器人和包装设计稿确认机器人分开，未配置时仍可在管理员后台打开实时看板：

- `PORTAL_DINGTALK_USAGE_BOT_ENABLED`
- `PORTAL_DINGTALK_USAGE_BOT_WEBHOOK`
- `PORTAL_DINGTALK_USAGE_BOT_SECRET`
- `PORTAL_DINGTALK_USAGE_BOT_AT_ALL`
- `PORTAL_DINGTALK_USAGE_BOT_TIMEOUT_SECONDS`

包装设计稿确认的钉钉待办配置。待办需要钉钉企业内部应用，不走群机器人 Webhook：

- `PORTAL_DINGTALK_TODO_ENABLED`
- `PORTAL_DINGTALK_TODO_APP_KEY`
- `PORTAL_DINGTALK_TODO_APP_SECRET`
- `PORTAL_DINGTALK_TODO_CREATOR_UNION_ID`
- `PORTAL_DINGTALK_TODO_BASE_URL`
- `PORTAL_DINGTALK_TODO_TIMEOUT_SECONDS`
- `PORTAL_PACKAGING_APPROVAL_SUPERVISOR_MOBILE`

给具体同事创建待办时，后台用户资料还需要维护对应的钉钉 `unionId`。

畅想镜像系统已退役；历史数据库和独立查询保留。参见 [退役说明](docs/changxiang_retirement_20261119.md)。

个人263邮箱接入默认关闭。启用后，每个已登录工作台账号只能连接自己的公司邮箱；收件箱可按页读取历史邮件，列表只缓存邮件头，正文按单封只读获取。用户可新建或回复邮件并先保存草稿，SMTP 发送还需要第二次人工确认；邮件详情显示附件名称、大小并支持逐个下载，附件仅在内存中转、不在工具站持久化。发送结果不确定时系统不会自动重试。

启用前在受控终端生成独立 Fernet key，并只写入服务器敏感环境文件：

```bash
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

然后配置 `PORTAL_MAILBOX_ENABLED=true`、`PORTAL_MAILBOX_CREDENTIAL_KEY=<生成值>` 和 `PORTAL_MAILBOX_ALLOWED_DOMAINS=orientgrow.com`。邮箱 Fernet key 必须与 `PORTAL_SECRET_KEY`、推送 HMAC、文档 HMAC 分别独立；正式环境验证器会 fail closed。正式站启用邮箱时还必须同时配置 `PORTAL_TRUST_PROXY=true`，并让 `GUNICORN_BIND` 只监听单个本机回环 TCP 地址，不能把 Gunicorn 直接暴露到公网。263 默认使用 `imap.263.net:993` 与 `smtp.263.net:465` 的 SSL 连接，邮箱页面只允许 HTTPS（本机回环调试除外）。用户登录263网页邮箱后，通过“右上角头像 → 设置 → 账户安全 → 客户端授权码”生成一次性显示的客户端授权码；不能填写网页登录密码，也不要把授权码发到聊天、邮件或截图中，只能直接粘贴到本人工作台页面。发布代码或仅配置示例不会自动启用功能。

不要把 API Key、Webhook、Secret、管理员密码或私钥写进普通文档。

## 本地启动

一键启动：

```bash
/Users/jackchen/Documents/Playground/local-tools-portal/启动内网工具站.command
```

手动启动：

```bash
cd /Users/jackchen/Documents/Playground/local-tools-portal
PYTHON_BIN="${PYTHON_BIN:-$PWD/.runtime/runtimes/python-$(cat .python-version)/bin/python3.11}"
test "$("$PYTHON_BIN" -c 'import platform; print(platform.python_version())')" = "$(tr -d '[:space:]' < .python-version)"
"$PYTHON_BIN" -m venv .venv
source .venv/bin/activate
PIP_CONFIG_FILE=/dev/null python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-tooling.txt
PIP_CONFIG_FILE=/dev/null python -m pip --isolated install --disable-pip-version-check --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple -r requirements-hashed.txt
python app.py
```

启动前可以单独执行依赖与 Office 转 PDF 门禁：

```bash
.venv/bin/python deploy/check_runtime_dependencies.py --profile local
.venv/bin/python deploy/office_pdf_preflight.py
.venv/bin/python deploy/system_capability_preflight.py
.venv/bin/python deploy/staged_gunicorn_preflight.py --app-dir .
```

项目 Python 版本由 `.python-version` 精确锁定为 3.11.16，本地与服务器必须一致；`requirements-tooling.txt` 以官方 wheel SHA-256 锁定构建工具 `pip==26.2.1` 与 `setuptools==84.0.0`，本地启动、首次 bootstrap 和每个新 release 都从官方 PyPI HTTPS 以隔离模式安装并校验；`requirements.in` 记录直接依赖，`requirements.txt` 锁定完整版本闭包，`requirements-hashed.txt` 记录 Mac arm64/Linux x86_64 wheel 哈希，安装固定使用 `--no-deps --require-hashes --only-binary=:all:`，避免两端各自重新求解出不同版本。`python-docx` 是 Checklist / Specification 读取 Word 参考资料的必需依赖。进仓单和装车明细的 PDF 输出还要求系统安装可启动的 LibreOffice；仅存在 `soffice` 文件或残留 wrapper 不算可用。Mac 可通过 Homebrew 安装或重装 LibreOffice，服务器应使用当前发行版的受控软件源安装，并可用 `soffice --headless --version` 检查。`管理内网工具站.sh` 会逐项核对 Python、pip/setuptools 双工具锁、运行依赖闭包、依赖版本、逐包导入、意外额外包和 `pip check`，还会实测 PDF/OCR 命令链与真实 Gunicorn HTTP。服务器 bootstrap 和候选发布入口要求 `.node-version` 固定的 Node.js 24.21.0 LTS，并在不执行生产 env 文件的前提下，以实际 systemd 服务用户和临时 HOME/runtime 完成 DOCX、XLSX 实转、全量测试与 HTTP smoke；任一门禁失败都不会切换线上版本。

运行环境升级、回滚与候选发布步骤见 [运行环境维护](docs/runtime_maintenance.md)。

前端 Lucide 图标固定为本地 `static/vendor/lucide/lucide.min.js`，不再在运行时执行 `unpkg @latest`；版本、来源、校验值和 ISC 许可证保存在同目录。

默认监听：

```text
http://127.0.0.1:8765
http://本机局域网IP:8765
http://本机主机名.local:8765
```

健康检查：

```bash
curl http://127.0.0.1:8765/health
```

本机也提供管理脚本：

```bash
./管理内网工具站.sh status
./管理内网工具站.sh start
./管理内网工具站.sh stop
```

## 线上部署

推荐线上布局：

```text
/opt/local-tools-portal              # 当前版本 symlink
/opt/local-tools-portal.releases/    # 不可变 release（代码 + 独立 .venv）
/etc/local-tools-portal.env          # 环境变量
/var/lib/local-tools-portal          # 持久 runtime 数据
local-tools-portal                   # systemd 服务名
127.0.0.1:8765                       # Gunicorn 内部监听
Nginx :80/:443                       # 对外入口
```

上传代码：

```bash
cd /Users/jackchen/Documents/Playground/local-tools-portal
./deploy/push_to_server.sh <user@host> /opt/local-tools-portal
```

整树推送默认只接受 clean worktree；确需发布已审核但尚未提交的受控变更时，必须显式设置 `PORTAL_ALLOW_DIRTY_DEPLOY=1`。脚本只按 Git tracked + 非 ignored 清单上传，并继续硬排除 `.runtime`、虚拟环境、缓存和输出目录。每次发布直接在最终不可变 release 目录内创建独立 `.venv`，用完整锁和 `--no-deps` 安装，再以实际 systemd 服务用户、最小环境和临时 runtime 完成依赖、Office 实转、PDF/OCR 系统能力、Node/JS、全量测试及真实 Gunicorn smoke。全部通过后才在部署锁内切换 current symlink、重启并执行内网连续健康与公网 smoke；任一步失败会恢复旧目录或旧 symlink、重启旧版并再次验证。首次上传若尚无 `.venv`，脚本只放置代码并明确提示继续执行下面的 bootstrap，不会把不完整初始化冒充发布成功。

精确候选发布与断线恢复：

```bash
./deploy/push_candidate_release.sh <candidate_root> <user@host> /opt/local-tools-portal
./deploy/push_candidate_release.sh --status <release_id> <user@host> /opt/local-tools-portal
```

候选必须包含源文件、源码清单、当前线上基线清单和验证元数据。发布器在部署锁内重新核对 current 与基线摘要；基线前进后必须重建候选。远端预检和切换由独立 systemd 作业执行，SSH 断开后按同一个 release ID 查询结果，不重发新候选。状态、结果与日志保存在 root-only 的 `.candidate-jobs` 目录。作业完成不等于业务验收：仍须检查线上源码摘要、依赖、健康、登录保护和运行数据。详见 [依赖安全与发布对齐说明](docs/TOOLING_SECURITY_AND_RELEASE.md)。

服务器初始化：

```bash
cd /opt/local-tools-portal
SERVICE_NAME=local-tools-portal \
ENV_FILE=/etc/local-tools-portal.env \
HTTP_SERVER_NAMES="121.43.152.194 orientgrow.com www.orientgrow.com" \
TLS_SERVER_NAME=121.43.152.194 \
HTTPS_REDIRECT_SERVER_NAME=121.43.152.194 \
NGINX_ENABLE_HTTPS=true \
ACME_WEBROOT=/var/www/letsencrypt \
TLS_CERTIFICATE_PATH=/etc/letsencrypt/live/121.43.152.194/fullchain.pem \
TLS_CERTIFICATE_KEY_PATH=/etc/letsencrypt/live/121.43.152.194/privkey.pem \
PORTAL_RUNTIME_DIR=/var/lib/local-tools-portal \
./deploy/bootstrap_remote.sh /opt/local-tools-portal
```

生成并启用 systemd / Nginx 配置：

```bash
cp deploy/generated/local-tools-portal/local-tools-portal.env.example /etc/local-tools-portal.env
# 按实际域名、Secret、AI、钉钉等配置修改 /etc/local-tools-portal.env

cp deploy/generated/local-tools-portal/local-tools-portal.service /etc/systemd/system/local-tools-portal.service
cp deploy/generated/local-tools-portal/local-tools-portal-packaging-reminders.service /etc/systemd/system/local-tools-portal-packaging-reminders.service
cp deploy/generated/local-tools-portal/local-tools-portal-packaging-reminders.timer /etc/systemd/system/local-tools-portal-packaging-reminders.timer
cp deploy/generated/local-tools-portal/local-tools-portal-packaging-preview-cache-gc.service /etc/systemd/system/local-tools-portal-packaging-preview-cache-gc.service
cp deploy/generated/local-tools-portal/local-tools-portal-packaging-preview-cache-gc.timer /etc/systemd/system/local-tools-portal-packaging-preview-cache-gc.timer
cp deploy/generated/local-tools-portal/local-tools-portal.nginx.conf /etc/nginx/conf.d/local-tools-portal.conf

systemctl daemon-reload
systemctl enable --now local-tools-portal-packaging-reminders.timer
systemctl enable --now local-tools-portal-packaging-preview-cache-gc.timer
systemctl enable --now local-tools-portal
nginx -t && systemctl reload nginx
```

包装审批催办由独立的 oneshot + systemd timer 每 5 分钟检查一次，不再由 Gunicorn Worker 内的 daemon thread 执行。发布时必须先安装并启用 timer，再重启应用服务；状态文件损坏或无法安全落盘时任务会失败关闭且不会发送，避免重启、并发 Worker 或落盘失败造成重复催办。

包装预览缓存也由独立的低优先级 oneshot + systemd timer 每 6 小时维护，不在网页请求或 Gunicorn Worker 启动时扫描目录。维护任务默认保留当前代际及无法确认的文件，只清理超过 30 天的明确旧代际、在 2GiB 软上限压力下超过 1 小时的明确旧代际，以及超过 1 小时的失败标记和异常 staging；冷渲染与维护任务使用同一把共享/独占文件锁，锁忙时本轮直接跳过。

`deploy/nginx.site.conf.template` 是受管 Nginx 的唯一事实源；renderer 同时生成 HTTP-only 或 80 + 443/ACME 配置，不再维护一份容易漂移的静态站点副本。`HTTP_SERVER_NAMES` 是可继续使用明文 HTTP 的主机列表，`TLS_SERVER_NAME` 是证书实际覆盖的单个主机，`HTTPS_REDIRECT_SERVER_NAME` 必须与其一致；因此示例中的公网 IP 会跳 HTTPS，而未被 IP 证书覆盖的 `orientgrow.com` 不会被错误跳转到证书不匹配的 HTTPS。旧的 `SERVER_NAME` 仍作为 HTTP 列表兼容别名，但多主机部署应使用上述三个显式变量。未显式填写 `PORTAL_PUBLIC_BASE_URL` 时，renderer 只取证书主机或 HTTP 列表中的首个有效主机，绝不会把带空格的 `server_name` 列表写成 URL。

公司官网与工作台可共用主域名：`orientgrow.com/` 与 `www.orientgrow.com/` 显示公司筹备页，工作台入口为 `https://orientgrow.com/tools/`，原 IP 入口继续保留。生成配置时设置 `PORTAL_HTTPS_DOMAIN=orientgrow.com` 和 `PORTAL_HTTPS_PATH_PREFIX=/tools`，应用设置 `PORTAL_PATH_PREFIX=/tools`。该方式复用主域名解析与证书。现场参数、续期及验收说明见 [域名入口配置](docs/orientgrow_domain.md)。


常用部署文件：

- `deploy/push_to_server.sh`
- `deploy/bootstrap_remote.sh`
- `deploy/render_server_configs.sh`
- `deploy/update_from_runtime.py`
- `deploy/gunicorn.conf.py`
- `deploy/systemd.service.template`
- `deploy/packaging-reminders.service.template`
- `deploy/packaging-reminders.timer.template`
- `deploy/packaging-preview-cache-gc.service.template`
- `deploy/packaging-preview-cache-gc.timer.template`
- `deploy/nginx.site.conf.template`
- `deploy/server.env.example`

发布前建议先做：

```bash
.venv/bin/python -m compileall app.py catalog portal_tools processors tests script_manifest.py script_catalog.py script_adapters.py script_runner.py
.venv/bin/python deploy/run_local_checks.py
.venv/bin/python deploy/check_runtime_dependencies.py --profile local
.venv/bin/python deploy/office_pdf_preflight.py
.venv/bin/python deploy/system_capability_preflight.py
.venv/bin/python deploy/staged_gunicorn_preflight.py --app-dir .
.venv/bin/python deploy/update_from_runtime.py --candidate-root /absolute/path/to/validated-candidate --dry-run
```

服务器 release 还必须运行完整隔离服务用户门禁（检查 Python 完整锁、Office 实转、PDF/OCR 系统命令、Node/JS、全量测试和真实 Gunicorn HTTP）：

```bash
APP_DIR=/opt/local-tools-portal \
SERVICE_NAME=local-tools-portal \
ENV_FILE=/etc/local-tools-portal.env \
./deploy/run_server_preflight.sh
```

发布后至少检查：

```bash
curl http://127.0.0.1:8765/health
curl -fsS https://tools.example.com/health
systemctl is-active local-tools-portal-packaging-reminders.timer
systemctl list-timers local-tools-portal-packaging-reminders.timer --no-pager
systemctl is-active local-tools-portal-packaging-preview-cache-gc.timer
systemctl list-timers local-tools-portal-packaging-preview-cache-gc.timer --no-pager
systemctl status local-tools-portal
nginx -t
```

## 项目结构

```text
app.py                         # Flask composition root 与遗留 glue；新业务逻辑优先进入明确 owner
wsgi.py                        # Gunicorn/systemd 入口
portal_settings.py             # 环境变量和站点配置
catalog/official_tools.py      # 正式工具目录事实源，数量见上方当前规模
catalog/renderers.py           # 正式工具页面/redirect 渲染归属
portal_tools/                  # 各业务路由、service、view model 与外部集成 owner
portal_tools/app_bootstrap.py  # 显式存储初始化与 worker 启动边界
auth_store.py                  # 用户、角色、登录、密码哈希
analytics_store.py             # 上传、下载、工具运行、AI 日志
portal_preferences_store.py    # 置顶、工具治理、功能授权
materials_erp_store.py         # 柬埔寨物料 ERP 数据层
product_library_store.py       # 产品资料库数据层
packaging_approval_store.py    # 包装设计稿确认数据层
department_catalog.py          # 部门定义
script_manifest.py             # 脚本批准清单、哈希与依赖闭包验证
script_catalog.py              # 只展示 Manifest 允许的共享脚本目录
script_adapters.py             # 脚本网页化适配
script_runner.py               # 隔离运行脚本并收集输出
processors/                    # 正式工具业务处理器
templates/                     # Jinja 页面
static/                        # 前端 JS/CSS
tool_library/scripts/          # 可共享/网页化的 Python 脚本
tool_library/data/             # 种子模板
deploy/                        # 部署脚本和服务模板
SPEC&Checklist/                # Checklist / Specification 参考资料和写作指南
data/ tmp/ output/ outputs/    # 本地样例、临时和验证输出
```

## 新增工具的常见方式

1. 正式工具：先读 `catalog/official_tools.py` 和 `catalog/renderers.py`，选择 `processors/` 或 `portal_tools/<feature>/` 的正确 owner，再补模板、运行路由和测试；不要继续把完整功能堆进 `app.py`。
2. 脚本工具：把脚本放进 `tool_library/scripts` 后，必须在 `tool_library/script_registry.json` 登记部门、适配器、SHA-256 和全部源码依赖；在 `script_adapters.py` 补表单/runner，并通过 `tests/test_script_manifest.py`。
3. 有状态工具：把真实运行数据放到 runtime，种子模板放到 `tool_library/data`，不要把上传文件、数据库或密钥写进代码目录。
4. 上线前至少做编译检查、页面打开检查和一条真实业务流程验证。
