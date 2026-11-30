# 工具站协作规则

- 先阅读 `docs/CURRENT_STATE.md`、`PROJECT_CONTEXT.md` 和 `docs/developer_onboarding.md`，再定位本次任务的所属模块。
- Jack 负责需求、验收、合并和正式发布。协作者从最新 `main` 创建 `codex/<task>` 分支，提交 PR；不要直接推送 `main`、移动共同起点标记或操作正式服务器。
- Jack 要求合并或上线时，使用可信版本的 `deploy/merge_release_pr.py` 合并已验证的 PR。Jack 本人提交并推送的更新免自审，无需再次申请管理员批准。同事的更新须由 Jack 在 GitHub 批准当前版本，禁止为同事使用管理员免审。
- 保留其他人的未提交工作。范围有交叉时先协调，不自动重写、删除或覆盖无关文件。
- 业务逻辑优先放在所属 `portal_tools/`、`processors/` 或 store，页面放 `templates/` 和 `static/`；不要默认把新功能写进 `app.py`。
- 公共入口、权限、数据库结构和发布配置的修改应与 Jack 对齐。修复必须保持现有登录和资料访问边界。
- 本地开发使用 `deploy/run_development.py`。不读取 Jack 私有运行配置、不复制 `.runtime/`、不连接线上数据库。密钥、用户数据和业务附件不能进入 Git。
- 通过 `deploy/run_local_checks.py` 显式运行相关测试模块；只检查本次改动及直接影响范围，不默认全站回归。交付时写明真实验证结果和未验证项。
- 畅想复刻和同步已退役，保留历史数据读取；产品匹配由用户手动完成；工资临时任务保留七天，不增加永久草稿或自动每日清理。
- GitHub 审核强制性以在线保护设置为准；`CODEOWNERS` 和本文本身不构成权限限制。
