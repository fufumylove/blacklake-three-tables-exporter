# 可发布回归与本机私有验收

默认 `deploy/run_local_checks.py` 的发现集合不依赖开发者桌面的真实订单或私有 `.runtime/agent_bootstrap.json`。这不是把缺失输入判为通过：可发布测试实际生成输入、调用转换器和维护表存储，并检查结果；真实样本检查作为独立的显式验收保留，不计入默认发布测试数。

## 畅想导入

`tests/changxiang_sales_import_fixtures.py` 只按固定规则生成合成数据，不读取、脱敏复制或打包真实业务工作簿。客户编码、订单号、商品号与 VPC 均为 `SYN-` 标识；格式必须的 `TARGET 040` 和港口名称仅用于验证解析分支。

- Vendor 门槛：37 合同、92 产品行、数量 121616，27 个无维护号、54 行保留单编号。
- Target 门槛：18 合同、89 聚合后产品行、数量 62826，81 个源 VPC；543 条合成维护记录中新增 26、原值不变 54、冲突 1，最终 569 条；5 合同使用 KH 客户。验证重复行合并、取消行排除、源 VPC 优先于冲突维护值、空源 VPC 回退维护值，且冲突不覆盖维护记录。
- 原始真实样本的计数和具体 VPC 断言仍保留在 `ChangxiangSalesImportPrivateSampleTests`。显式执行时输入缺失会失败，不会跳过或假通过。真实样本仅在本机读取，任何发布包都不包含它们。

可发布专项检查：

```sh
.venv/bin/python deploy/run_local_checks.py tests.test_changxiang_sales_import tests.test_docs_consistency -v
```

本机可选真实样本验收（需要原桌面工作簿）：

```sh
.venv/bin/python deploy/run_local_checks.py tests.test_changxiang_sales_import.ChangxiangSalesImportPrivateSampleTests -v
```

## 上手配置契约

`docs/agent_bootstrap.example.json` 是纯合成的最小公开结构示例，不是服务器连接配置，不包含地址、账户、密钥或私有配置路径。默认测试核验公开结构、与项目文档的安全边界，以及拒绝失效 authority、fail-open、提前读取敏感配置等反例。同一检查器可显式检查本机私有配置；失败消息只包含字段标签，不包含私有值。

```sh
.venv/bin/python deploy/run_local_checks.py tests.test_docs_consistency.PrivateAgentBootstrapTests -v
```

公开契约通过并不表示任意一台电脑的私有配置已通过验收。该可选命令缺少私有配置时会失败，不应在服务器发布阶段运行。

## Nginx 环境能力

真实 Nginx 集成测试仍需要现成 Nginx 可执行文件；合成 fixtures 不能替代它。没有二进制的环境仍会明确跳过该项，应在具有 Nginx 的隔离服务器测试环境执行并单独报告。不得为使数字一致而假造通过，或无授权安装/改动系统服务。
