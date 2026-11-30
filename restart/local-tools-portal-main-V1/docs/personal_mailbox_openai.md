# 个人邮箱 OpenAI 配置

2026-11-04：本地已完成切换，尚未部署。个人邮箱生成回复草稿使用 OpenAI `gpt-6.1-terra`，其他工具保留原有 AI 配置。

## 配置

- `PORTAL_MAILBOX_OPENAI_MODEL`：默认 `gpt-6.1-terra`。
- `PORTAL_MAILBOX_OPENAI_API_KEY`：邮箱专用密钥，优先于文件；只写入私密运行环境，不写入代码或普通文档。
- `PORTAL_MAILBOX_OPENAI_API_KEY_FILE`：纯文本密钥文件路径，仅服务用户可读写（权限 `600`）。
- 本地未指定文件路径时，读取当前操作系统用户的 `~/.config/local-tools-portal/openai-api-key.txt`。测试隔离环境不会读取此文件。
- 发布时单独为服务用户配置上述专用密钥或私密文件路径；本地密钥文件不进入发布包，不同步本地 runtime。

接口固定使用 `https://api.openai.com/v1/responses`。不读取全站的 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL` 或对应 `PORTAL_OPENAI_*` 配置，避免把 OpenAI 密钥发往原 DeepSeek 服务。

## 行为

只有用户确认后，当前邮件正文和回复要求才发送到 OpenAI；不提交附件、不扫描整个邮箱、不自动发送邮件。草稿保留可编辑与人工确认发送流程，并记录服务商和模型。

使用 medium 推理、最多 4096 输出 token、60 秒超时、禁用 SDK 自动重试，设置 `store=False`；该参数不代表供应商完全不保留任何安全日志。请求失败、额度不足、权限不足或输出不完整时，不生成模板冒充 AI 草稿，也不回退到 DeepSeek。页面仅显示固定错误信息，不显示供应商原始响应、密钥或请求体。站内 analytics 只记操作元数据，不写入邮件正文或草稿正文。

实现：`portal_tools/mailbox/ai_service.py`；`app.py` 保留邮件提示、正文提取与审计装配；`portal_tools/mailbox/routes.py` 映射安全错误文案。

## 验证

- `tests.test_personal_mailbox_ai`、`tests.test_personal_mailbox`、`tests.test_personal_mailbox_provider`、`tests.test_personal_mailbox_store_security`：58 项通过。
- WSGI 启动边界测试 1 项通过；改动 Python 文件编译通过，7 个相关文件的定向密钥扫描无发现。
- 用不含真实邮件的测试提示调用已配置的 `gpt-6.1-terra`：成功收到非空完整输出；未发送邮件。
- 已验证东京直接调用及阿里云经隧道调用 gpt-6.1-terra 成功（均为合成提示，无真实邮件）；整批发布待验收。
- 仓库既有 Git pack 损坏使 `git diff` 无法读取基线；本次未修复或重置 Git。以后发布仍需从现场基线构建精确候选并复核差异。

官方参考：[GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra)、[文本生成与 Responses API](https://developers.openai.com/api/docs/guides/text)。

## 东京转接

`PORTAL_MAILBOX_OPENAI_PROXY_URL` 可配置为 `http://127.0.0.1:18888`，仅接受明确的 IPv4 回环地址和有效端口；留空使用直接连接。模型、API 目标域名和证书校验不变，其他工具不受影响。

阿里云的 `alashow-mailbox-tunnel` 服务通过固定主机密钥校验的 SSH 隧道连接东京的 `alashow-mailbox-relay`。独立 SSH 身份限制来源服务器、仅允许本地转发至网关回环端口，禁止 shell、PTY、X11 和 Unix socket 转发。网关代码为 `deploy/mailbox_openai_tunnel.py`，仅允许 CONNECT 到 `api.openai.com:443`，最多 16 个连接，每个最长 120 秒；无公网监听、邮件落盘或访问日志。OpenAI 密钥只放阿里云服务用户私密文件，东京只转发 TLS 加密字节。

运维检查：两端相应 systemd 服务应为 active，且阿里云通过回环网关调用模型成功。隧道中断时只影响邮箱 AI，错误会显示为生成失败，不降级到其他服务商。禁用隧道时清空专用代理配置，并确认直接连接可用；恢复可重新启用两个专用服务。东京现有服务及公网 443 端口保持原配置。
