# 公网 IP HTTPS 发布前授权与执行清单

当前畅想 v2 推送强制 HTTPS。若暂时没有正式域名，可使用 Let’s Encrypt 的 short-lived IP certificate，但证书有效期仅 160 小时，必须把自动续期、告警和回滚视为发布的一部分。

## 2026-07-14 已实施状态

- 负责人已确认 IP 控制权、Subscriber Agreement、CT 日志、无邮箱 ACME 账户、Certbot 安装、443、Nginx 和自动续期授权。
- 已安装 Certbot 5.6.0，并为 `121.43.152.194` 签发 short-lived IP certificate；SAN 是该公网 IP。
- 当前证书有效期为 2026-07-13 15:15:07 UTC 至 2026-07-20 07:15:06 UTC。
- `certbot-renew-local-tools-portal.timer` 已启用并在每天 00:00、12:00 各检查一次，另加最多 1 小时随机延迟；renew deploy hook 依次执行 `nginx -t`、平滑 reload 和公网 HTTPS `/health`。2026-07-14 staging dry-run 与生产 not-due 检查均成功，当前证书未被无意义重复签发。
- 443、TLS 1.2/1.3、证书链和 HTTPS `/health` 已从公网验证。
- release `20260714-085756` 完成 HTTPS 与平台安全基线；后续工作台 release `20260714-104951` 只精确发布目录、页面、公共前端资产、回归测试和事实文档，没有改写 Nginx、Certbot、证书账户、systemd timer 或线上持久 runtime。公网登录、受保护页面和连续健康窗口均纳入每次发布后验收。

## 实施前必须由负责人确认

- 有权控制该公网 IP，并有权代表使用主体接受签发时展示的 Subscriber Agreement。
- 是否提供 ACME 联系邮箱；是否向 EFF 分享邮箱，默认建议不分享。
- 知悉证书及 IP 标识会进入公开的 Certificate Transparency 日志。
- 授权安装 Certbot 5.4 或以上版本、创建 ACME 账户和 systemd timer。
- 授权开放云安全组与 firewalld 的 TCP 443、修改并 reload Nginx。
- 授权把公共基址、推送 URL、代理头和 Secure Cookie 一并切换到 HTTPS。
- 明确维护窗口，以及续期故障时选择临时回退 HTTP还是暂停强制 HTTPS 功能。

## 最小安全顺序

1. 备份 Nginx、应用环境、firewalld 和 systemd 状态；保持现有 HTTP 可回滚。
2. 配置独立 ACME webroot，确保 `/.well-known/acme-challenge/` 在 80 端口不经过 Flask、登录或跳转。
3. 先用 staging 验证，再使用 `shortlived` profile 申请一次生产 IP 证书。
4. 手工配置 Nginx 443；先 `nginx -t`，成功后仅 reload，不启用 HSTS。
5. 分别开放 firewalld 与云安全组的 443，并从外部验证证书链、SAN、`/health`、登录和受保护路由。
6. 再切换应用公共基址、推送地址和 Secure Cookie；普通 HTTP 才可跳转 HTTPS，ACME challenge 永久例外。
7. systemd 每天至少两次运行 `certbot renew`；deploy hook 必须先 `nginx -t`，再 reload 和 HTTPS 健康检查。
8. 对剩余有效期设置 72/48/24 小时三级告警；至少观察两次真实自动续期后才标记稳定。

官方参考：

- <https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability.html>
- <https://letsencrypt.org/2026/03/11/shorter-certs-certbot>
- <https://eff-certbot.readthedocs.io/en/stable/using.html#renewing-certificates>
