---
name: local-tools-portal
description: Use when working on Jack Chen's local-tools-portal / 本地内网工具站 / 阿拉秀工具站 / 工具站skill, especially when the task requires understanding the local folder, website architecture, .runtime contents, cloud server connection, deployment, or online troubleshooting.
---

# local-tools-portal（工具站skill）

Use this skill for `local-tools-portal`, “本地内网工具站”, “阿拉秀工具站”, “工具站skill”, cloud deploy/runtime questions, or requests to understand the whole system.

## Ground Rules

- Work from `/Users/jackchen/Documents/Playground/local-tools-portal` unless the user points elsewhere.
- Treat `/Users/jackchen/Documents/Playground/local-tools-portal` on its current tracked `main/origin/main` as the release source of truth. Confirm its HEAD, upstream, and worktree status before choosing an edit surface.
- Choose the edit surface after inspecting risk and worktree state. Small, scoped changes may be made directly in the formal checkout while preserving unrelated dirty files. Use `/Users/jackchen/Documents/Playground/local-tools-portal_final_revise` only when isolation materially helps and it is a clean Git worktree based on the current formal HEAD.
- If `final_revise` is stale, dirty, has a missing upstream, or differs without an explained patch, do not sync from it. Preserve its entire directory when ignored/runtime files matter, then rebuild a clean worktree from the formal HEAD or explicitly report the mismatch.
- If editing in a verified `final_revise`, run affected checks there first, sync only the intended files back to the formal checkout, then verify file hashes and dependency identity; reuse passing results when inputs are identical. Never treat revise as release authority by itself.
- Read project context before acting: `PROJECT_CONTEXT.md`, then `.runtime/新Agent快速上手清单.md`.
- Read `.runtime/本地敏感配置记录.md` only when a task needs server login, admin credentials, AI keys, hidden admin path, restart/deploy commands, or other sensitive values.
- Never repeat secrets, passwords, tokens, private keys, or full sensitive command lines in user-facing replies or new docs.
- Never store real passwords, tokens, cookies, private keys, signed session values, or secret-bearing commands in Memory, rollout summaries, logs, test fixtures, or ordinary documentation. If a credential-like value appears in history, stop repeating it, request rotation, and write an ad-hoc Memory correction note only when the user explicitly requests a Memory update; never rewrite append-only history directly.
- Treat `.runtime/` as private local runtime data. Do not publish it, rsync it, commit it, or copy it into ordinary docs.
- Treat `/var/lib/local-tools-portal` as the real online persistent runtime. Do not overwrite it with local data unless the user explicitly asks for a migration and backup.
- Do not blindly add new tool code to `app.py`. Before writing code, choose the smallest correct owner module and keep `app.py` as thin as practical.
- Preserve existing public URLs, endpoint names, and template context keys during modularization unless the user explicitly asks for a behavior change. Treat auth exemptions and machine-auth bypasses as security boundaries: change them only with explicit fail-closed behavior and dedicated regression tests.

## 畅想镜像退役（2026-11-19 用户决定）

- 不再建设或恢复畅想/Q8 复刻系统；移除镜像入口、编辑工作台、同步、推送接收、后台 worker 及对应测试。旧文档中的未完成复刻任务不再是待办。
- 必须保留已导出的历史数据库、原始快照、附件和图片，不删除或迁移 `.runtime/changxiang_mirror/`、`/var/lib/local-tools-portal/changxiang_mirror/`、现有 Q8 MySQL 导出库及只读访问工具。路径名中的 mirror 是历史命名，不代表还要恢复镜像服务。
- 保留独立数据问答、包装审稿的数据读取、销售合同文件导入、采购合同历史数据及 ERP；最小历史读取层为 `portal_tools/q8_data/`。继续执行现有账号/资料权限，不因移除镜像扩大读取权限。
- 已暂停的畅想同步与复刻自动化保持暂停；除非用户以后明确改变决定，不重新启用，不创建替代同步或重建任务。线上独立 `q8-mail-sync.service` 也已停用并屏蔽；`q8-mirror-db.service` 是保留历史数据库的读取服务，不得因名称含 mirror 停止或删除。

## Product Selection Policy

用户于 2026-09-14 明确要求：产品匹配全部在对话框中由用户手动进行、选择和确认。不得在工具站接入 DeepSeek 或其他模型做自动匹配，不新增或启用视觉/向量索引、相似度评分、自动推荐、匹配 worker 或同类自动化。维护、优化、依赖更新及“全部完成并上线”不构成启用这些功能的授权。现有产品库可作为只读资料来源，普通编号/名称/关键词检索可以保留。不要把 pending 索引、未配置模型或关闭的 worker 当成必须修复的故障。具体资料对照规则见 `/Users/jackchen/.codex/skills/trend-product-matcher/SKILL.md`。

## Salary Retention Policy

工资核算不新增正式业务草稿；临时任务保留 7 天，在新建任务时按年龄清理。用户在本地自行保存存档。不要将这项要求扩展为永久存储或自动每日清理任务。

## First Read Order

1. Current formal/revise Git HEAD, upstream/worktree, and dirty-state checks.
2. `docs/CURRENT_STATE.md`, `README.md`, `PROJECT_CONTEXT.md`, and `.runtime/新Agent快速上手清单.md` as navigation only; verify drift-prone claims against current code and tests.
3. `catalog/official_tools.py` and `catalog/renderers.py` for official tool metadata and rendering ownership.
4. The relevant owner under `portal_tools/<feature>/`, then its matching `*_store.py`, `processors/`, template, and static assets.
5. `portal_settings.py` and the relevant tests/route snapshot.
6. `app.py` only around application composition, global guards, route registration, and the remaining legacy seam.
7. `script_catalog.py`, `script_adapters.py`, `script_runner.py`, and `tool_library/` only for shared-script work.

When the task involves cloud access, also read:

1. `.runtime/agent_bootstrap.json`
2. `.runtime/本地敏感配置记录.md`
3. `/Users/jackchen/Documents/Playground/local-tools-portal/.runtime/update-local-tools-portal.command` if present

## Architecture Summary

- Flask app: `app.py` (legacy central entry; avoid adding large new feature blocks here)
- Settings/env: `portal_settings.py`
- WSGI/Gunicorn entry: `wsgi.py`
- Startup/storage/worker boundary: `portal_tools/app_bootstrap.py`
- User/auth DB layer: `auth_store.py`
- Upload/run/download/AI analytics: `analytics_store.py`
- ERP DB layer: `materials_erp_store.py`
- Official tool catalog: `catalog/official_tools.py`
- Tool renderer registry: `catalog/renderers.py`
- Official processors: `processors/`
- Feature routes: prefer dedicated modules or Flask Blueprints for new multi-route feature families.
- Feature services/view models: prefer dedicated modules when logic is not request-routing glue.
- Current modular owners:
  - Admin console routes/view models: `portal_tools/admin_console/`
  - General homepage assistant: `portal_tools/assistant_chat/`; never reads Q8 business data.
  - Changxiang reports: `portal_tools/changxiang_ai_query/business_reports.py`; default sales uses PurchasePlans ShippingDate and OrderQty, not accounting revenue.
  - BTS marks: `portal_tools/bts_mark/`, `processors/bts_mark.py`; keep purple printing-height instructions.
  - Finance routes: `portal_tools/finance/routes.py`
  - Purchase routes: `portal_tools/purchase/routes.py`
  - Ecosurety routes: `portal_tools/ecosurety_components/routes.py`
  - Quality routes/service: `portal_tools/quality/routes.py`, `portal_tools/quality/service.py`
  - Label splitter routes/service: `portal_tools/label_splitter/`
  - Salary reconciliation routes/service: `portal_tools/salary_reconcile/`
  - Product library routes/import/inbox/permissions/view model: `portal_tools/product_library/`
  - Materials ERP routes/service/view model: `portal_tools/materials_erp/`
  - Historical Q8 export readers/permissions: `portal_tools/q8_data/`; mirror system retired.
  - Packaging approval view models/notifications: `portal_tools/packaging_approval/` (some legacy route/state logic remains in `app.py`)
  - Product-definition Brainstorm: `portal_tools/design_brainstorm/`
  - DingTalk gateways/control: `portal_tools/dingtalk/`
  - Assistant file/tool guidance: `portal_tools/assistant_guidance.py`
- Pages: `templates/`
- Frontend assets: `static/`
- Shared script library: `tool_library/scripts`
- Script registry: `tool_library/script_registry.json`
- Script approval and dependency validation: `script_manifest.py`
- Deployment: `deploy/`
- Local runtime: `.runtime/`
- Online runtime: `/var/lib/local-tools-portal`

项目文档及源码扫描应在遍历前排除 `.venv`、`.runtime` 等非发布目录，不能先遍历依赖和历史数据再过滤；排除项不得扩大到实际发布文件或削弱检测规则。

## Common Commands

Inspect structure:

```bash
rg --files -g '!*node_modules*' -g '!*.png' -g '!*.jpg' -g '!*.pdf' | sed -n '1,240p'
find .runtime -maxdepth 3 -type f -print | sort
rg -n "@app\.(get|post|route)|add_url_rule|Blueprint" app.py portal_tools
```

Local checks (choose affected test modules; no-argument discovery is reserved for an explicitly requested whole-site audit or demonstrated broad impact):

```bash
.venv/bin/python deploy/run_local_checks.py tests.test_<affected_module> -v
# Compile only changed Python files; check only affected JavaScript and templates.
git diff --check
.venv/bin/python app.py
curl http://127.0.0.1:8765/health
```

Runtime-driven deploy:

```bash
.venv/bin/python deploy/update_from_runtime.py --candidate-root /absolute/path/to/validated-candidate --dry-run
.venv/bin/python deploy/update_from_runtime.py --candidate-root /absolute/path/to/validated-candidate --release-id <release-id>
.venv/bin/python deploy/update_from_runtime.py --status <release-id>
```

Manual server bootstrap shape:

```bash
SERVICE_NAME=local-tools-portal \
ENV_FILE=/etc/local-tools-portal.env \
SERVER_NAME=tools.example.com \
NGINX_ENABLE_HTTPS=true \
ACME_WEBROOT=/var/www/letsencrypt \
TLS_CERTIFICATE_PATH=/etc/letsencrypt/live/tools.example.com/fullchain.pem \
TLS_CERTIFICATE_KEY_PATH=/etc/letsencrypt/live/tools.example.com/privkey.pem \
PORTAL_RUNTIME_DIR=/var/lib/local-tools-portal \
./deploy/bootstrap_remote.sh /opt/local-tools-portal
```

## Workflow: Understand The System

1. Start with `docs/CURRENT_STATE.md`, `PROJECT_CONTEXT.md`, and README.
2. Build a map of top-level files and directories using `rg --files` and targeted reads.
3. Read `catalog/official_tools.py`, `catalog/renderers.py`, and the target `portal_tools` owner before inspecting the relevant `app.py` registration/guard seam.
4. For official tools, read the matching `processors/*.py` and template.
5. For shared script tools, read `script_registry.json`, `script_adapters.py`, the script under `tool_library/scripts`, and `script_runner.py`.
6. For stateful behavior, identify the relevant runtime directory in `.runtime` or `/var/lib/local-tools-portal`.
7. Summarize findings with paths and behavior; omit secrets.

## Workflow: Code Placement Before Editing

1. Inspect formal HEAD/upstream/status first, then choose the smallest safe edit surface. Use `local-tools-portal_final_revise` only when isolation is useful and after proving it is a clean worktree based on the current formal HEAD.
2. Before adding code, inspect existing owners: `portal_tools/`, `processors/`, `catalog/`, `*_store.py`, `script_adapters.py`, `script_runner.py`, `templates/`, `static/`, and any existing feature-specific modules.
3. Put business processing in `processors/` or a focused service module, not in Flask route bodies.
4. Put persistence and database operations in the matching `*_store.py` layer or a new store module.
5. Put UI markup in `templates/` and browser behavior/styles in `static/`.
6. For a new feature with several routes, create a dedicated route module or Flask Blueprint and register it from `app.py` with only minimal glue.
7. Modify `app.py` directly only for shared app setup, global guards, route registration, compatibility shims, or very small legacy-route changes. Official catalog entries belong in `catalog/official_tools.py`, not `app.py`.
8. When touching an existing `app.py` feature family, consider extracting the changed helper/view-model/route group into the correct module if that can be done safely within the task scope.

## Workflow: Refactor Or App.py Slimming

1. For risky multi-file refactors, prefer a clean formal-HEAD-aligned `local-tools-portal_final_revise`; for narrow changes, work directly in the formal checkout if that better preserves a coherent dirty tree. Never continue a stale or dirty revise clone without preserving and rebuilding it first.
2. Keep each migration narrow: routes, view models, importers, permissions, job state, or worker helpers should move as one coherent owner at a time.
3. Preserve URL rules, endpoint names, request methods, auth behavior, redirects, and template context names. Use `app.add_url_rule(..., endpoint=...)` when moving legacy bare endpoints.
4. Add or update baseline assertions in `tests/test_baseline.py` for moved route modules, service dataclasses, and one safe workflow or smoke path.
5. Run affected tests through `deploy/run_local_checks.py` with explicit module names and check the changed-file diff. Check Manifest only when shared scripts or their execution boundary changed. The launcher creates isolation before application imports.
6. Sync only intended files back to the formal checkout. Reuse passing results when candidate hashes, dependencies and relevant configuration match; rerun only checks invalidated by differences. Preserve unrelated changes.
7. When deployment is authorized, use the validated candidate. Verify health and affected workflow online; verify login/auth or module ownership only when those boundaries changed. Server checks cover environment-specific behavior, not an automatic duplicate full suite.
8. Record current facts in `docs/CURRENT_STATE.md` or the focused live audit document. Keep `docs/refactor_phase1_migration_report.md` and `网站重构执行计划-Codex修订版.md` as historical ledgers rather than updating their old counts as current truth.

## Workflow: Admin Pagination UX

- Admin pages use `.admin-pagination` plus `static/app.js` fetch/history handling so clicking a module's page links updates that module while preserving scroll position.
- When adding new admin pagination, prefer the existing `.admin-pagination` markup and query-parameter pattern instead of plain full-page links that jump to the top.
- If JavaScript is unavailable, links should still work as normal navigation; progressive enhancement is the expected behavior.

## Workflow: Cloud Connection Or Deployment

1. Read `.runtime/agent_bootstrap.json` to locate the sensitive config, public URL, update script path, and online runtime path.
2. Read `.runtime/本地敏感配置记录.md` only for the exact secret values needed to run the task; ordinary code, UI, review, and documentation work must not read it by default.
3. Run `.venv/bin/python deploy/update_from_runtime.py --candidate-root <absolute-candidate> --dry-run`; it validates the exact candidate, current online release and baseline file hashes without upload.
4. For every release, build a candidate from a fresh read-only live baseline and an explicit finished-file allowlist. Deliver only candidate source through the persistent job. Never edit an active immutable release or deploy the whole dirty checkout. Reconnect with `--status <release-id>` before retrying an uncertain deployment.
5. After deploying, verify health/service status and the affected tool workflow. Check login/permissions when those boundaries changed; use a safe real input/output example when upload/download behavior changed. A redirect alone is not authenticated workflow acceptance.
6. For moved modules, verify affected server module ownership. Use explicit affected test modules via `deploy/run_local_checks.py` for any necessary server tests; reuse matching candidate evidence instead of rerunning unrelated suites.
7. Report what was checked without exposing passwords, keys, private IP credentials, or hidden admin secrets.

## Workflow: Proportional Release Checks And Environment Reuse

用户于 2026-11-19 明确要求：以后每个新功能上线只做对应有关的检查，不做浪费时间的无效检查。本节优先于旧文档中“每次全量、两地重复、所有页面逐一验收”的要求；本次主动要求的全站检查不成为日后每次上线的固定步骤。

- 先列出本次实际改动 → 受影响行为/直接依赖 → 对应检查。每项检查必须回答一个具体风险；不能说明关联的检查不运行。
- 功能改动：检查该功能主流程、失败分支及实际涉及的权限/数据状态/调用方。新功能补充必要行为测试，不为可逆低影响改动或代码逐字映射额外编造测试。
- 页面/样式：只验收受影响页面和布局；响应式变化才检查相应电脑/手机视口。纯后端变动无需重拍全站截图。纯文档/skill 修改只核对规则、链接与格式，不运行业务全套测试。
- 共享代码按真实调用关系扩大到直接受影响模块；数据库只检查受影响存储、迁移与消费者，依赖只检查受影响导入/运行能力。不能仅因改了 app.py、路由、数据库、依赖、增加文件或映射缺失就断定必须全站回归。
- 仅用户明确要求全站检查，或有具体证据表明影响确实横跨全站且无法可靠收窄时，才运行全量。说明扩大范围的依据。
- 使用 `deploy/release_checks.py plan --base <fresh-live-baseline-source> --candidate <candidate-source>` 检查实际差异。当前脚本映射不全，`full` 可能仅表示未映射，不代表存在全站风险：先查 reason、确认 owner 和调用方，补充有测试依据的精确映射后再执行；不要临时改名规避规则、伪造通过或关闭所有检查。发布器映射修订属于发布代码变动，须单独验证其选测行为，不能声称仅修改 skill 就已改变线上脚本。
- 测试通过的证据绑定候选文件哈希、依赖和相关配置。同一份代码从隔离目录复制到正式目录不自动使结果失效；仅在输入改变、测试失败或出现新的风险时重跑关联检查。服务器保留必要的环境/启动验证，不机械重复本地全部测试。
- 上线后检查服务健康及本次功能关键路径；鉴权改动才扩展登录/角色检查，文件转换改动才跑对应格式样本，不顺带运行无关 Office/PDF、Q8 全历史同步、AI 生图或通知发送。
- 保留精确发布清单、部署锁、独立候选启动验证及失败回滚。沿用已验证的依赖环境复用与离线 wheelhouse，不因小改动重建依赖；细节见 `docs/release_optimization.md`。
- 检查失败先区分真实功能回归、过期夹具/代码截取缺依赖和环境问题；仅修复本次关联项，无关历史失败单独记录，不扩展成全站整改。不得删除有效断言或把未运行/失败写成通过。
- 检查通过且本次问题闭环后停止。交付只简述修改、相关检查结果和仍存在的具体限制，不追加无关全面审计。

## Workflow: Server Data-Disk Placement

- For production storage work, read `docs/storage_policy.md` in the formal checkout. `/var/lib/local-tools-portal` must be an actual mounted device different from `/`; if absent, stop before creating or copying data. Do not fall back to `/tmp`, `/var/tmp`, `/root`, or the code release directory for server business scratch data.
- Business data stays in its runtime module. Server temporary conversions/uploads use `runtime/tmp`, application caches use `runtime/cache`, deployment builds and tests use `runtime/deploy-tmp`, candidate-job logs and manifests use `runtime/deployment-jobs`, Nginx buffers use `runtime/nginx`, and operational backups use `runtime/ops-backups`. Explicitly set `TMPDIR` and `SQLITE_TMPDIR` for standalone server scripts; do not repurpose `HOME` or `CODEX_HOME` to move caches.
- The user's latest retention instruction on 2026-09-14 supersedes the earlier three-version count: retain every code version from the past three weekdays, plus the active version at any age. Use Asia/Shanghai and rewind 72 weekday hours; Saturdays/Sundays consume no time. Monday 09:00 therefore retains versions since the preceding Wednesday 09:00, including versions released during the weekend. Use timestamps in release IDs; touching directories or creating archives never renews retention. There is no fixed version count, extra seven-day exemption, or permanent old-version archive. `deploy/archive_system_data.py` keeps its historical name but now previews deletion; `--apply` shares the deployment lock and deletes obsolete release directories and their archive/receipt pairs. In-use candidates stop cleanup for inspection. For a manual exact-file release, run this entrypoint after successful health checks; managed promotion already calls it. Report cleanup failures without rolling back a successful release. The explicit `--prune-legacy-archives` option removes only complete verified legacy deployment archives; do not interpret this version rule as permission to delete independent business databases or business backup roots.
- `deploy/install_storage_policy.py --apply` installs persistent directory and service policies. Inspect live configs and preserve a rollback copy before running it; finish with Nginx config validation, service health, mount identity, and actual temporary-file placement checks. Keep backup file permissions intact; avoid recursive ACL changes to all archives.
- 用户于 2026-09-17 对独立业务备份要求“去掉重复内容，留下最新的版本”：按同一业务及恢复用途仅保留最新可用副本。新备份和业务操作验证成功后，用明确清单清理被替代的旧副本及已完成导入的暂存包，不再压缩转存旧副本。数据库或导入事务备份缺少图片、附件时不能替代完整备份，须保留最新完整备份所需内容；检查数据库完整性、数据盘挂载、进程及链接引用后再删。不得误删当前业务数据，也不要把代码的三个工作日规则套到业务备份；此规则由业务备份运维流程落实，代码发布清理脚本仍不遍历 `runtime/backups`。
- When a manual storage cutover stops the main service, record and pause the three packaging timers first, wait for any running packaging jobs to finish, and restore only the previously active timers in a finally/rollback path. The reminder services want the main service and can otherwise cancel its stop job when a timer fires.
- These paths apply to the cloud server. Mac local artifacts retain their requested local destinations.

## Workflow: Runtime Data

- Local default runtime is `.runtime` unless `PORTAL_RUNTIME_DIR` is set.
- Online runtime should be `/var/lib/local-tools-portal`.
- `auth/users.db` contains real users and password hashes.
- `auth/analytics.db` contains upload, generated file, tool run, and AI logs.
- `purchase_inbound/`, `label_splitter/`, `label_split_jobs/`, `mark_tools/`, `materials_erp/`, `product_library/`, `salary_reconcile_jobs/`, `translation_jobs/`, `checklist_spec_jobs/`, `changxiang_mirror/`, and `packaging_approval/` are stateful.
- Seed templates live under `tool_library/data`; runtime copies may diverge from seeds.

## Safety Checks

Before edits or deploys:

- Check `git status --short`.
- Confirm whether target data is code, seed template, local runtime, or online runtime.
- Avoid unrelated refactors.
- Do not use destructive Git commands.
- Do not overwrite runtime databases or production templates without an explicit backup plan.
- External integrations must fail closed when machine credentials are missing. Compare secrets with constant-time helpers and require HTTPS for secret-bearing requests.
- Never use external identifiers directly as file paths. Validate the identifier, construct a safe filename, resolve the candidate, and prove it remains inside the intended base directory.
- Add dedicated tests for missing/invalid credentials, traversal attempts, request limits, replay/idempotency, and unchanged state after failure whenever an external write endpoint changes.
- Treat `docs/CURRENT_STATE.md` as the current documentation snapshot and keep `tests/test_docs_consistency.py` aligned with catalog, Manifest, and route counts. Mark old architecture/migration numbers as historical instead of silently reusing them.
- For a code release, run `tests/test_secret_hygiene.py` once against the exact candidate and reuse that evidence when candidate inputs are unchanged; documentation/skill-only local edits do not require a release suite. It scans tracked and unignored publishable files, reports only file/line/rule, and must never print a suspected credential value. Private runtime and append-only Memory require separate scoped review and credential rotation when a literal has escaped.
