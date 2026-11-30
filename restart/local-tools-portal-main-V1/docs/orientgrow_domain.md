# 公司官网与工作台路径

目标入口为 `https://orientgrow.com/tools/`；公司主页 `https://orientgrow.com/` 与 `https://www.orientgrow.com/` 使用独立筹备页。原 IP HTTPS 工作台保留。此方式复用主域名已有 DNS 和证书，不需要 tools 子域名记录。

## 配置约定

```sh
PORTAL_HTTPS_DOMAIN=orientgrow.com
PORTAL_HTTPS_PATH_PREFIX=/tools
PORTAL_PUBLIC_BASE_URL=https://orientgrow.com/tools
PORTAL_PATH_PREFIX=/tools
PORTAL_TRUST_PROXY=true
TLS_SERVER_NAME=121.43.152.194
CHANGXIANG_SYNC_PUSH_URL=https://121.43.152.194/api/changxiang_mirror/push
```

前两个变量用于 `deploy/render_server_configs.sh`，其余应用变量写入服务器私有环境文件。机器同步继续使用原 IP 的固定签名路径，不能把 `/tools` 添加到机器同步地址。原 IP 证书、ACME 目录、站点 include、上传限制与超时沿用现场设置；重建配置时必须保留这些参数。

`configure_path_nginx.py` 在域名 TLS 块先剥离 `/tools`，再匹配原有受保护 location，因此机器接口限额和维护模式仍生效。域名代理固定发送 `X-Portal-Path-Prefix: /tools`；IP 代理清除此头。Gunicorn 必须只监听回环地址，不能允许用户直接伪造该可信头。

应用路由、JSON 字段和业务文件保持原有协议。`portal_tools/path_mount.py` 适配页面 URL 属性、重定向与独立的 `/tools` 会话 Cookie；`static/path_mount.js` 为页面脚本提供网络和导航路径转换。新增脚本必须在 fetch、导航、动态模块与资源 URL 的浏览器边界使用该助手，不能直接发往主域名根路径。HTML 内的 import map 通过 `portal_mount_url` 适配。

公司官网后续可替换筹备页，需要保留 `/tools` 转发、ACME 和 TLS 续期配置。主域名证书覆盖 orientgrow.com 与 www；原 IP 使用独立证书。续期由现有 `local-tools-portal-tls-renew.timer` 执行。

## 验收与回滚

先发布经过验证的应用候选，再切换网关和公共链接地址。确认根路径公司页、`/tools` 到 `/tools/` 跳转、登录后导航、静态资源、上传下载、未登录接口保护、原 IP 入口、ACME 验证和服务状态。路径方案需要完整公共核心回归及电脑/手机浏览器验收。

上线前的网关和环境备份放在服务器数据盘 `ops-backups`。配置切换失败时恢复同次备份并验证 Nginx 后重载；应用版本通过正式发布工具回滚。不能恢复到之前主域名根路径直接运行工作台的旧配置。

发布维护检查同时接受 `/tools` 作为公网根路径，后续更新会验证工作台维护页。旧的 `/tools/<tool_id>` 工具入口在此挂载下对应 `/tools/tools/<tool_id>`，由工具目录生成映射，避免与挂载前缀混淆。
