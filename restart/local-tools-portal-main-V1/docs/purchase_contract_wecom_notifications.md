# 阿拉秀工作台采购合同审批 · 企业微信群提醒

采购在阿拉秀提交合同或变更，工作台根据该笔业务的审批人名单，通过指定内部群的机器人发出提醒。两位领导同时负责同一笔变更时，群里出现一条消息，同时 @ 两人，共用一个详情链接。打开链接后，审批人登录工作台查看最新状态、批准或退回。群成员都能看到群消息，合同详情继续按工作台的账号权限开放。

## 在采购审批群取得机器人地址

在企业微信**电脑客户端**打开预定使用的内部群，确认采购、严总、张总等需要提醒的人已经入群。进入「管理聊天信息 → 消息推送 → 自定义消息推送」，创建名为“阿拉秀采购审批”的机器人，保存并复制它的 Webhook 地址。如果群内已有用于这个用途的消息推送机器人，可让创建人取出其地址。若没有该菜单，先让群主检查群类型和企业对创建机器人的限制。

群机器人的地址决定消息发到哪个群，地址中的 key 相当于发送凭证。由维护人将完整地址录入采购服务的受控环境。此方式只使用群 Webhook 和成员账号，之前申请的自建应用可以保留，无需填写 CorpID、AgentID 或应用 Secret。

官方操作图：[企业微信 5.0 获取群 Webhook](https://cloud.tencent.com/document/product/1759/128391)。[腾讯群机器人 @ 指定成员说明](https://cloud.tencent.com/document/product/1263/71731)。

## 配置阿拉秀工作台

由维护人配置现有 `purchase-contract-integrations.service` 的受控环境，启用前保持网页上的登记开关关闭。在受控环境运行 `.venv/bin/python deploy/check_purchase_wecom.py`，群模式只离线检查地址格式，无需访问企微接口。

| 环境变量 | 群提醒的设置 |
| --- | --- |
| `PORTAL_PURCHASE_CONTRACT_WECOM_CHANNEL` | `group` |
| `PORTAL_PURCHASE_CONTRACT_WECOM_GROUP_WEBHOOK` | 目标采购群的完整机器人地址 |
| `PORTAL_PURCHASE_CONTRACT_WECOM_ENABLED` | `true`。服务端默认关闭 |
| `PORTAL_PUBLIC_BASE_URL` | 员工手机能打开的工作台 HTTPS 根地址。站点挂在 `/tools` 时包含该前缀 |
| `PORTAL_PURCHASE_CONTRACT_DINGTALK_ENABLED` | 只发企业微信时设为 `false`，避免同一事件跨渠道重复提醒 |

管理员打开「阿拉秀工作台 → 采购合同 → 上传与配置 → 企业微信通知配置」，将每个工具站账号绑定到该成员在**企业通讯录中的 UserID**。严总、张总各绑定本人账号，付款审批人和财务也按人绑定。业务流程决定本次 @ 谁。Webhook 无法查询群成员或验证员工手机是否产生提醒，首次试发需成员核对。

有本机人员绑定文件时，点击「载入本机预配名单」并选择该 JSON 文件。页面用成员完整姓名匹配现有工作台账号，只填入唯一匹配的空白项。管理员核对预填结果，特别是严正、张颖春两位核实人，点击「保存企微配置」后绑定才会生效。已有不同绑定、重名或账号冲突需逐项核实；工作台上没有账号的成员会跳过。载入名单不会创建账号或变更采购流程权限。文件在浏览器内处理，只有点击保存后的表单绑定会提交给工作台。

维护人从企微通讯录导出表的「姓名」「账号」两列准备名单，保存为 UTF-8 JSON。例如 `{"version":1,"members":[{"name":"示例甲","userid":"demo_a"}]}`。名单由管理员在本机保管。

保存绑定，等待现有采购定时任务读取配置。确认页面显示企微投递已就绪后，打开登记开关，再创建新的测试事项。后台按业务事件组装文本消息，在 `mentioned_list` 中填写人员，以登录后的详情链接引导处理。群消息只展示固定事项和详情链接；合同号、供应商、价格、变更依据、付款资料均在工作台内查看。

## 各流程的收件人和链接

| 阿拉秀上的操作 | 群里 @ 谁 | 点击后打开 |
| --- | --- | --- |
| 采购提交合同或初审通过 | 该合同本轮审批人 | 合同审批区 |
| 提交已发合同变更处理依据 | 本次变更记录中的核实人 | 合同中的这笔核实记录 |
| 提交价格、部分转厂等演示变更 | 本轮严总和张总 | 同一笔变更的前后对照 |
| 提交付款申请或退回后重提 | 本轮付款审批人 | 对应付款申请 |
| 付款审批通过 | 该笔申请指定的财务 | 同一笔付款申请 |
| 合同、付款或变更退回 | 该笔业务的采购负责人 | 当前记录、退回结果和可用操作 |

价格与部分转厂的专门演示页仍由 [本地变更演示开关](purchase_contract_amendments_demo_20261126.md) 控制。已有的正式总表变更核实流程也支持群提醒。

## 试发、查看结果与补发

1. Jack 确认测试群和试发时间，请两名获准的群成员在场。采购在该环境提交一笔虚构变更。检查群中是否只有一条相应消息，并分别向两位成员确认是否真的被 @。
2. 两人各自点击同一链接，登录后核对变更记录。一人核实后，另一人再打开原链接，应看到最新结果。让无权的测试账号点击相同链接，应被拒绝。
3. 在合同详情查看投递记录。“接口接受”表示企微接受群消息。每名成员在手机上的 @ 和阅读需要另行验收。对本地已经明确失败的成员绑定，修正后由管理员补发对应人员。企业微信已接受、但实际未产生 @ 时，核对群成员资格和 UserID，再安排单独验收。
4. 限流或明确尚未发出的请求由后台限次重试。请求发出后响应丢失时，先在群里核对结果。暂停或更换群前关闭登记开关，让定时任务读取变更；重新启用后从新事项开始，防止把历史队列发到另一个群。

群机器人没有用于验证真实群收件的只读测试。非发送检查可核对地址格式、开关、成员绑定和 HTTPS 详情地址。手机实际收件、群名、两位成员的 @、正式发布均由 Jack 或管理员在获准环境验收。

## 可选的个人应用消息

需要给个人私发应用卡片时才使用自建应用，将 `PORTAL_PURCHASE_CONTRACT_WECOM_CHANNEL` 设置为 `personal`，配置 `PORTAL_PURCHASE_CONTRACT_WECOM_CORP_ID`、`PORTAL_PURCHASE_CONTRACT_WECOM_AGENT_ID` 和 `PORTAL_PURCHASE_CONTRACT_WECOM_SECRET`，并核对应用可见范围和服务器可信出口。受控环境中的 `.venv/bin/python deploy/check_purchase_wecom.py` 通过 gettoken 和 agent/get 检查该应用。[企业微信应用接口说明](https://developer.work.weixin.qq.com/document/path/90236)。

## 隔离验证记录

2026-11-27 使用虚构成员、临时采购数据库和模拟的企微接口，通过 140 项相关检查。测试从采购定时任务入口执行，验证正式总表变更核实和演示价格变更均只向群内提交一条消息，同时 @ 两位核实人，并附同一笔变更的工作台链接。付款退回重提、通过后交财务、单人补发、发送限流、响应丢失和切换目标群均覆盖。另验证了登录返回、无权访问以及个人应用卡片。目标采购群、手机实际 @ 和从企业微信打开正式工作台仍待现场验收。

另用虚构账号通过 3 项名单预填检查，并在独立浏览器中验证选文件时仅在本页预填，点击保存后刷新可读回。重名、已绑定其他人、手工修改过的账号均留给管理员核对。浏览器试验全程关闭企微通知。管理员配置页截图见[配置前](images/purchase-wecom/setup-before.png)和[配置后](images/purchase-wecom/setup-after.png)。

在项目固定的 Python 和 Node 环境中运行：

```bash
.venv/bin/python deploy/run_local_checks.py \
  tests.test_purchase_contracts tests.test_purchase_contract_lifecycle \
  tests.test_purchase_contract_amendments tests.test_purchase_contract_returns \
  tests.test_purchase_contract_wecom tests.test_purchase_contract_notice_login \
  tests.test_purchase_wecom_timer tests.test_purchase_wecom_preflight tests.test_purchase_wecom_group \
  tests.test_purchase_wecom_roster \
  tests.test_baseline.PortalBaselineTest.test_route_snapshot_matches \
  tests.test_docs_consistency tests.test_secret_hygiene -v
```
