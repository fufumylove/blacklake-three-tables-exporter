# AI 图片工作台交付说明（2026-11-11）

## 范围与入口

在现有 Flask / Jinja 工作台集成，复用员工登录、管理员身份、CSRF 与私有 runtime。导航「AI 工具 · 图片生成」，正式工具目录「设计 → AI 图片生成」，页面 `/ai-images/`，目录别名 `/tools/ai_images`。使用站点子路径部署时由既有路径前缀机制处理 URL。

普通内部员工只可查看自己的任务、提示词、图片、下载和历史；管理员可切换「全部员工图片」，查看、下载及继续编辑全员图片。删除只限本人；管理员的查看权不自动扩展为删除他人作品。游客禁用。文件不在 static 下，任何图片请求均重新验证身份及所有权。

已实现文字生图、最多十六张参考图编辑、八种快捷模板、参数选择、一次 1–10 张、轮询进度、放大、原图下载、提示词复制和复用、结果继续编辑、分页历史、删除文件、个人日/月额度、管理员调额及暂停、按用户/模型/状态/日期统计和 USD 费用估算。可选部门额度尚未实现。

## 文件清单

新增：
- `portal_tools/ai_images/__init__.py`、`config.py`、`store.py`、`service.py`、`routes.py`、`worker.py`
- `templates/ai_images.html`、`static/ai_images.css`、`static/ai_images.js`
- `tests/test_ai_images.py`
- `deploy/ai-images.env.example`、`deploy/ai-images-worker.service.template`
- 本说明

小范围接入：`app.py`、`catalog/official_tools.py`、`catalog/renderers.py`、`templates/_auth_bar.html`、`templates/_admin_nav.html`、`tests/route_snapshot.json`、`tests/test_app_startup_boundary.py`、`tests/test_baseline.py`、`tests/test_guest_access.py`、`tests/test_materials_erp_operations_v2.py`、`tests/test_materials_erp_permissions_v2.py`、`deploy/mailbox_openai_tunnel.py`、`README.md`、`docs/CURRENT_STATE.md`。这些文件原有未提交变更保留，不能把整个工作区直接作为本功能发布内容。

## 数据库与存储

应用显式 bootstrap 新增幂等初始化步骤，独立建立 `${PORTAL_RUNTIME_DIR}/ai_images/images.db`（SQLite WAL，schema user_version=2），不修改员工或其他业务表。四张表：tasks（任务、用量和额度账本）、quotas（用户额度覆盖）、settings（管理员开关）、previews（受权限保护的过程图）。图片放在同目录下随机任务 ID 子目录中；原文件名不参与路径生成。

升级无需手工 SQL。备份整个 ai_images 目录，数据库应使用 SQLite backup 或先停 worker/网页写入再备份。回退代码后保留目录即可。删除历史清除提示词及关联图片，保留不含提示词的用量账本；成功任务删除后不返还额度。文件清理失败在 worker 重启时重试。

## 配置与密钥

配置样例见 `deploy/ai-images.env.example`。真实密钥写入服务用户独占、权限 600 的私密文件，通过 `/etc/local-tools-portal.env` 中的 `AI_IMAGES_API_KEY_FILE` 引用，不要通过浏览器或代码库配置。

| 变量 | 默认 | 说明 |
|---|---|---|
| AI_IMAGES_API_KEY_FILE | 空 | 服务用户可读的 600 权限密钥文件；不继承全站 OPENAI 配置 |
| AI_IMAGES_API_KEY | 空 | 可选专用密钥，优先于文件 |
| AI_IMAGES_PROXY_URL | 空 | 可选回环 CONNECT 通道，生产复用东京转接 http://127.0.0.1:18888 |
| AI_IMAGES_ENABLED | false | 总开关，未开启不能提交 |
| AI_IMAGES_MODELS | 空 | 逗号分隔的、已确认账号可用的模型白名单 |
| AI_IMAGES_DAILY_LIMIT | 20 | 默认用户日任务次数 |
| AI_IMAGES_MONTHLY_LIMIT | 200 | 默认用户月任务次数 |
| AI_IMAGES_CONCURRENCY | 2 | 独立 worker 并发，1–4 |
| AI_IMAGES_TIMEOUT | 300 | 单次 HTTP 读取超时，30–600 秒 |
| PORTAL_RUNTIME_DIR | .runtime | 生产应使用既有持久运行目录 |

已加入截图中的全部 11 个模型 ID：`chatgpt-image-latest`、`gpt-image-1-mini`、`gpt-image-1.5`、`gpt-image-2`、`gpt-image-2-2026-04-21`、`gpt-image-2.5-flare`、`gpt-image-2.5-flare-2026-09-08`、`gpt-image-2.5-sunburst`、`gpt-image-2.5-sunburst-2026-09-08`、`gpt-image-2.6-flare`、`gpt-image-2.6-sunburst`。启用哪些模型仍由后台环境白名单决定。

「图片设置」「高级设置」及选项已中文化，Output format 与格式名称保留英文。2.6 支持自动/低/中/高/超高/最高画质、默认/低/中/高复杂度、PNG/JPEG/WebP/SVG/GIF、自动/透明/不透明背景、自动/低内容审核、0–3 张生成过程图。尺寸包含自动、正方形、横版、竖版、2K 2560×1440、4K 3840×2160 以及自定义（服务器验证边长、比例及像素预算）。旧模型按已核实能力收窄选项。

JPEG/WebP 有压缩质量，GIF 有帧数和时长（使用自动尺寸，需 GIF preview 权限），SVG 限单张文生图、不接收参考图。SVG/GIF 不支持流式过程图。SVG 返回内容在后台验证无脚本及外链，并用隔离内容策略提供预览。SVG/GIF 不能直接作为静态参考图继续编辑。流式多图按单张依次调用，实际过程图落盘并经权限接口轮询展示。模型目录与八种模板集中在 config.py；未来供应商可实现 generate(params, refs, user_id) 接口。目标固定为官方 HTTPS Images API；支持管理员配置的 IPv4 回环 CONNECT 通道，TLS 仍校验官方证书，不继承系统代理。模型可选不表示已经验证该公司账号的权限。

## 异步任务与额度

网页请求只校验并持久化任务，独立 worker 轮询 pending → processing → completed/failed。SQLite 写事务同时完成去重及额度预占，多个 Gunicorn 进程共享账本。每次任务占 1 次额度，图片数量另行记录，最高 10 张；失败释放额度。上海时区日/月边界，每用户每分钟最多 6 次新任务。

单独 worker 用文件锁防止第二个服务实例重复执行，同一进程线程池限制全局并发。重启时遗留 processing 标记失败且不重发，防止无法确认的外部调用重复计费。普通生成请求遇明确 HTTP 429 最多重试两次；流式请求失败不自动重试；超时、连接异常、5xx、拒绝生成均不自动重发。失败提示不回显供应商原始响应或密钥。管理员暂停阻止新任务提交及排队任务领取，已经调用中的任务允许正常结束。

数据库 attempts 在每次实际 HTTP 请求前持久化计数，包括 429 重试和流式多图分拆请求。管理员页面标注为「API 请求数」。API usage 原文存储，按官方 GPT-Image-2.5 / 2.6 文本输入 $5、图片输入 $8、图片输出 $30 / 百万 token 估算 USD。旧模型、SVG（另含作者模型成本）或缺失用量显示未知，未包括失败/中断时无法获得的费用，绝不当作精确账单。

## 本地与服务器运行

本地启动现有网页应用后，另开独立进程（使用相同环境）：

```sh
.venv/bin/python -m portal_tools.ai_images.worker
```

生产部署遵守现有不可变 release、全量预检与基线校验。将 worker service 模板的 `__APP_USER__`、`__APP_GROUP__`、`__APP_DIR__`、`__ENV_FILE__` 替换为现有服务参数，安装为 `local-tools-portal-ai-images.service`，daemon-reload 后 enable/start。worker 的 APP_DIR 应与网页当前版本一致，切换版本时也应重启此 worker。先等待旧任务完成或按模板 650 秒停止期限处理，再切换 worker。首次安装并 enable 后，worker 通过 PartOf 与 WantedBy 绑定网页主服务，后续发布停止／重启网页服务会同步停止／启动 worker。

无需新增 Python 依赖；复用 Flask、Pillow、httpx。仅网页进程启动而没有 worker 时，任务会停在等待状态。

## 验证与待配置项

专项测试覆盖普通用户越权（历史、详情、下载、删除、继续编辑）、管理员全员查看、去重、并发额度与领取、失败释放、暂停、非法参数和图片、路径穿越、删除保留额度、重启恢复、错误脱敏，以及模拟官方文生图／参考图编辑／429 重试。测试使用隔离临时数据库与模拟供应商，不产生实际 API 费用。

当前专项 12 项测试通过，补充的东京转接及既有付款页面访客拒绝检查合计 16 项通过。完整工作台回归及正式发布仍由发布门禁执行，最终结果另存本次私密发布记录。付款页面原本未开放给访客，本次仅补全该拒绝行为的测试，不修改其访问权限。完整预检首次运行 5140 项，5 项原有采购测试因旧样例未填现有必填类别、样式断言过严而失败；对应测试数据和断言已修正，12 项采购流程测试单独复验通过。最终发布仍须通过服务器完整检查，不能把这次初次失败运行记为全量通过。

隔离浏览器已完成页面加载、11 模型列表、提交、完成显示、SVG/JPEG/旧模型参数联动、管理员调额与暂停恢复、结果继续编辑，以及 1440px 和 390px 无页面横向溢出验证；浏览器界面验证使用模拟供应商。服务器通过现有东京通道完成了真实文生图、参考图编辑和流式生成；真实应用的隔离验收验证了员工本人访问、其他员工拒绝、管理员全员查看、匿名登录跳转。独立 worker 启动、重复进程拒绝和优雅退出已验证。上述检查不等同于正式发布后的网页验收；上线后另外通过正式网址检查真实生成、编辑、下载及权限。

东京 CONNECT 网关仅允许 api.openai.com:443，回环监听、连接并发限制和 TLS 证书验证保持不变；连接总时长上限从 120 秒调整为 600 秒，生产图片 HTTP 超时配置为 600 秒。11 个模型均已在公司凭据返回的模型列表中确认可访问，但尚未逐一付费生成，也未逐项验证 SVG/GIF、4K 和最高画质。GIF 仍可能需要额外 preview 权限，服务返回不支持时将显示失败提示并释放工作台额度。

生产专用凭据文件位于 `/var/lib/local-tools-portal/private/ai-images-api-key.txt`（服务用户独占、600 权限），由 `/etc/local-tools-portal.env` 引用。密钥不进入交付包或网页。默认每人每日 20 次、每月 200 次；管理员可在图片页面调整。

官方模型能力及接口依据：[图像生成文档](https://developers.openai.com/api/docs/guides/image-generation)，[官方价格表](https://developers.openai.com/api/docs/pricing)。本次已验证东京出口的实际连通性；公司账号及使用范围仍须符合[支持国家和地区](https://developers.openai.com/api/docs/supported-countries)要求，网络连通不代表供应商的使用资格认证。

## 2026-11-23 历史参考图查看（待合并、未发布）

历史记录增加“上传原图 / 参考图”区域，按保存顺序显示缩略图、放大查看和下载参考原图；生成结果单独标注，下载按钮改为“下载生成图”。没有参考图的记录显示明确空态。旧记录直接读取已有 refs，无需迁移；继续编辑时使用的生成图也属于该任务参考图。既有上传流程保存的是标准化 PNG，不能恢复上传时的原文件名、原编码或元数据，页面明确说明保存格式。

复用受保护的文件入口，通过 `kind=reference` 读取 refs。普通员工仅访问本人记录，管理员沿用全员查看权，删除规则不变；引用文件丢失、索引越界或路径越界返回 404。无新增数据库结构、后台任务或真实 AI 调用。

验证：通过隔离入口运行 `tests.test_ai_images`，14 项通过，覆盖多图、空参考图、继续编辑来源、下载、本人/他人/管理员/未登录访问、失败记录、丢失与删除文件及路径边界。JS 语法与差异格式检查通过。正式环境及真实历史附件尚未验收，由 Jack 合并和发布。

本地开发站使用合成图片验证了两张参考图加载、放大查看及电脑/390px 手机布局。页面截图：[改动前](images/ai-image-references/before.png)、[电脑](images/ai-image-references/desktop.png)、[手机](images/ai-image-references/mobile.png)。未调用真实生图接口。
