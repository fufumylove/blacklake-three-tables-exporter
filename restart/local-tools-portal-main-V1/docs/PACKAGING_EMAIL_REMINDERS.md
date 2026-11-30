# 包装设计稿小时汇总邮件

## 最终通知分流

小时汇总邮件启用后，包装设计稿的外部通知按以下规则分流；邮件通道不会包裹或改写保留的钉钉通知。

钉钉只保留：

- 现有审核待办催办：每 24 小时一个提醒档位；稿件逾期后仍沿用这条提醒每天继续发送。逾期只是这条提醒的后续状态，不再新增独立的“过期事件”通知。
- 全员审核通过通知。
- 修改审核人（参与人变更）通知。
- 现有个人钉钉 Todo 的创建、更新和完成逻辑；个人待办不改。

其余流程更新进入小时汇总邮件：新建确认流程、上传新版本、提出修改、撤回确认、新增评论或回复、标记内部完成、存档校样和删除校样。管理员手动触发的非日常合成通知不进入邮件。

上述新分流只在 `PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED=true` 时生效。开关为 `false` 的上线预备阶段不发送邮件，也不提前改变当前线上通知行为。

## 合并规则

- 时区固定为 `Asia/Shanghai`，按自然小时分组，例如 `10:00–10:59`。
- 同一个收件人在同一个自然小时内，无论涉及多少次更新、多少个稿件，最多收到 1 封汇总邮件。不同收件人的内容按各自相关事件单独生成。
- 同一稿件在一小时内的多次评论与回复合并为数量和最新留言；同一稿件的多个版本只保留当前版本作为处理入口，并明确旧版本已被替代。
- 邮件发送前只读包装设计稿主库，以发送时的当前版本、当前状态和是否仍需处理为准。已经完成、存档或删除的稿件归入“仅供知悉”，不会继续显示为待办。
- worker 每 5 分钟检查一次已经关闭的小时窗口，并保留 5 分钟关窗缓冲。因此 `10:00–10:59` 的内容会在窗口关闭并经过缓冲后发送，而不是每次修改立即发送。
- 不扫描历史流程，不迁移旧邮件催办账本，也不补发开关启用前的事件。只有新开关启用后实际入队的事件才会进入小时汇总。

## A+B 纯文本模板

邮件使用纯文本，不使用 HTML 按钮。A 部分先汇总“需要处理”的当前待办，B 部分列出“仅供知悉”的状态变化；同一稿件的版本变化、留言和最终状态在一处合并。链接以带说明的完整 HTTPS 地址输出。

主题示例：

```text
【包装设计稿·小时汇总】2个稿件有更新，2项待处理｜10:00–10:59
```

正文示例：

```text
您好：

10:00–10:59 共收到 6 条包装设计稿更新，
已合并为 1 封邮件。

需要您处理（2）

1. 午餐包十件套包装｜V3
   更新：提出修改
   说明：条码位置需要右移，英文说明请统一字号。

合并后的待办：
请直接查看并处理当前版本 V3。

[打开当前版本] https://example.invalid/packaging-approval/1

2. Target 226336-006_01｜V2
   更新：新增评论及回复 3 条
   最新留言：请确认正面警示语与客户原稿是否一致。

合并后的待办：
V1 已被 V2 替代，请直接审核当前版本 V2。

[打开当前版本] https://example.invalid/packaging-approval/2

【仅供知悉】

1. 午餐包彩盒｜V4
   本小时更新：2 条
   10:32  标记内部完成
   10:50  存档校样
   当前状态：已存档

当前无需您处理。

[打开当前版本] https://example.invalid/packaging-approval/3

请以邮件中的当前版本和当前状态为准。

此邮件由阿拉秀工作台自动发送，请勿直接回复。
```

实际邮件会按收件人姓名、稿件数量、事件数量、当前版本和当前状态动态生成；示例地址不是生产地址。

## 邮箱身份与收件目录

- 发件人由 `PORTAL_PACKAGING_EMAIL_SENDER_USER_ID` 指定，必须是已在个人工作台连接 263 邮箱的工具站用户。
- 后台任务只解密这一名发件人的客户端授权码；授权码不得写入环境文件或收件目录。
- 收件地址按包装设计稿可选人员的工具站 `user_id` 查询独立邮箱目录 `email_recipients.db`，不会读取收件人的邮箱授权码。
- 每封实际发出的小时汇总都在同一次 SMTP 投递中固定密送 `it@orientgrow.com` 留存备份；作为备份地址时不出现在 To、Cc 或正文中。主收件人就是该地址时按大小写不敏感去重，只投递一份。
- 缺少有效邮箱映射的收件人会被记录为跳过，不自动改投钉钉；钉钉保留项和个人 Todo 不受影响。

## 配置与默认关闭状态

旧的“24 小时邮件催办”不得恢复；24 小时和逾期后的每日催办只保留在钉钉。生产环境必须显式保留：

```dotenv
PORTAL_MAILBOX_ENABLED=true
PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED=false
PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED=false
PORTAL_PACKAGING_EMAIL_SENDER_USER_ID=<已连接263邮箱的工具站用户ID>
```

`PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED` 默认值为 `false`。代码发布、数据库准备和只读预检均不得擅自把它改为 `true`。只有收到明确启用指令并通过启用门槛后，才把新开关改为 `true`；旧开关 `PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED` 在任何阶段都必须保持 `false`。

个人邮箱的独立 Fernet key、允许域名及 263 IMAP/SMTP 配置仍按 `deploy/server.env.example` 设置。不要把任何邮箱授权码写入环境文件；授权码只能由对应发件用户在个人工作台提交。

## 独立执行与状态

- runner：`deploy/run_packaging_email_reminders.py`
- 只读预检：`deploy/run_packaging_email_reminders.py --check`
- systemd：`<service>-packaging-email-reminders.service` / `.timer`
- 检查周期：每 5 分钟
- 业务侧失败 outbox：`<PORTAL_RUNTIME_DIR>/packaging_approval/packaging_approval.db` 内的 `packaging_email_event_outbox` 和收件人快照表；它只记录启用期间新写入的评论、回复和删除事件。
- 小时事件与发送账本：`<PORTAL_RUNTIME_DIR>/packaging_approval/email_hourly_digests.db`
- 进程锁：`<PORTAL_RUNTIME_DIR>/packaging_approval/email_hourly_digests.lock`

邮件队列、业务侧 outbox、进程锁和发送账本均与钉钉的定时提醒状态独立，不读写 `dingtalk_reviewer_reminders.json`，也不改动钉钉 Todo 状态。评论、回复和删除先与业务写入在同一 SQLite 事务内持久化来源 ID 和收件人 `user_id` 快照；runner 每次先把这些 intent 幂等写入小时事件账本，再处理已关窗的 SMTP 发送。跨库写入暂时失败时 intent 保持待处理；若跨库写入已成功但回写前进程中断，下一次得到同一稳定键的 `duplicate` 后再完成确认，不会产生第二条小时事件。每个业务事件使用持久来源 ID 去重；发送前先持久化当前收件人和小时窗口的认领记录，并使用确定性的 Message-ID。

明确失败最多自动尝试 3 次。若 SMTP 是否已接收无法确认，则记录为 `send_unknown`，不自动重发，以免产生重复邮件；进程中断留下的 `sending` 也会恢复为 `send_unknown` 并让 runner 返回异常状态。

## 只读预检

`--check` 即使在小时邮件开关为 `false` 时也会执行完整就绪检查，但它必须始终保持只读：

- 不创建或迁移小时汇总 SQLite，不创建进程锁文件。
- 不创建、认领或修改业务侧 email outbox；只读核对其 schema、触发器和“是否与小时邮件开关同为启用或同为关闭”的状态。
- 不连接 SMTP，不发送测试邮件。
- 只读核对收件目录、包装设计稿主库、业务侧 outbox、已连接的发件账号及授权信息；若小时汇总库已经存在，只读核对其 schema。

预检通过时 JSON 应满足 `email_event_outbox_ready=true`、`email_event_outbox_failed=0`、`email_digest_ready=true`、`email_digest_failed=0`，且两类 error code 为空。开关仍关闭时两个 `enabled=false` 是预期结果，不代表预检失败。

## 启用门槛

只有同时满足以下条件并收到明确启用指令，才能开启小时邮件：

1. 精确发布已经完成，线上新旧邮件开关均为 `false`，且发布过程没有发送邮件。
2. `deploy/validate_server_env.py` 通过；旧邮件开关明确为 `false`，发件人 ID、邮箱域名、独立凭据密钥和 263 固定配置均有效。
3. 以生产服务用户运行一次 `--check`；结果为 ready，且预检前后没有新增或改写小时汇总 SQLite、锁文件，也没有 SMTP 调用。
4. 包装设计稿可选人员与邮箱目录已核对；允许缺邮箱的明确例外已经记录，不把缺邮箱自动回退到钉钉。
5. 专项路由与模板测试通过，并确认现有钉钉 24 小时/逾期每日提醒、全员通过、修改审核人通知及个人 Todo 均保持原逻辑。
6. 将 `PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED` 改为 `true` 后再启动小时 worker/timer，观察首个完整关窗结果，确认同收件人同小时只有一封、当前版本和当前状态正确；普通收件人的邮件在不可见的 SMTP 信封中包含备份地址，主收件人为 `it@orientgrow.com` 时不重复投递。
7. 评论、回复和删除这三类先写业务库的事件，必须具备可重放的失败 outbox；不能只依赖请求内的一次跨库入队。业务 outbox 的 `delivery_enabled` 必须与小时邮件开关一致：两者关闭时不会记录事件，两者开启时才捕获新事件。对应故障恢复测试通过前，不得开启发送。

启用动作不扫描历史，也不把旧催办记录导入新队列。

## 回滚

需要停止小时邮件时：

1. 立即把 `PORTAL_PACKAGING_EMAIL_HOURLY_DIGESTS_ENABLED` 改回 `false`，并停止/禁用小时邮件 timer，确认没有正在运行的 service。
2. `PORTAL_PACKAGING_EMAIL_REMINDERS_ENABLED` 继续保持 `false`；不要用旧邮件催办代替小时汇总。
3. 保留 `email_hourly_digests.db` 作为审计证据，不删除、不迁移、不改写钉钉提醒状态或个人 Todo。
4. 再次启用前先核对旧库中的未发送队列，明确处理陈旧事件，避免把停用期间之前的残留当作新邮件发送。

新开关关闭后，小时邮件不会继续入队或发送；钉钉和个人 Todo 按各自现有链路继续运行。
