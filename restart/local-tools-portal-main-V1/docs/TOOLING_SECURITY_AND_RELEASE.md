# 依赖安全与发布对齐

核验日期：2026-09-05。本文记录锁定策略，实际安装与发布结果以当次私有验收证据为准。

## 本次范围

- Python 保持 `3.11.13`，业务运行锁 `requirements.txt` / `requirements-server.txt` 不变。存在新版本不等于必须立即升级；跨大版本更新应单独验证兼容性。
- `requirements-tooling.txt` 同时精确锁定 `pip==26.2.1` 和 `setuptools==84.0.0`，使用官方 wheel 的 SHA-256；所有安装入口从显式官方 HTTPS 索引隔离安装，不重新求解业务依赖。
- 工具锁、包缺失或版本漂移一律阻止启动/发布检查。严格运行检查同时核对业务闭包、版本、导入、额外包与 `pip check`。
- setuptools 保留为明确受管的构建工具，避免不同 Python/venv 初始化默认值造成差异；不把它算作业务直接依赖。本次不对正在运行的生产虚拟环境原地升级。

## 安全依据与边界

官方 [pip 26.2.1](https://pypi.org/project/pip/26.2.1/) 覆盖 [GHSA-qwm4-qh6w-59xr](https://osv.dev/vulnerability/GHSA-qwm4-qh6w-59xr) 的修复版本；官方 [setuptools 84.0.0](https://pypi.org/project/setuptools/84.0.0/) 覆盖 [GHSA-cx63-2mw6-8hw5](https://osv.dev/vulnerability/GHSA-cx63-2mw6-8hw5) 与 [GHSA-h35f-9h28-mq5c](https://osv.dev/vulnerability/GHSA-h35f-9h28-mq5c) 的修复版本，并支持本项目 Python 3.11。

上述公告主要涉及构建/安装工具，不代表应用业务代码已经遭利用。既往业务依赖扫描未发现已知漏洞只说明当时扫描范围和漏洞库结果，不应表述为“全部依赖永久安全”。后续业务更新应重新扫描并单独做功能回归。

## 交付与验收

1. 从当前线上不可变 release 生成安全源码清单，审查与正式 checkout 的逐文件差异；线上历史备份留在旧 release，不混入新源码。
2. 候选绑定精确基线与源码摘要；工具安装、完整测试和依赖门禁均在新 release 的独立环境内完成。预检失败不切换 current。
3. 发布作业由独立 systemd 服务执行并保留私有状态与结果；断线后查询同一 release ID。切换前在部署锁内再次核对基线，失败按既有回滚流程恢复。
4. 发布后核对源码内容、Python、两个工具版本、业务锁、`pip check`、连续健康、登录保护和只读运行数据检查。代码部署不等于 ERP 写入验收或真实邮件送达。
5. 完成正式 Git 提交与推送，确认本地 HEAD、远端分支和已发布源码一致；工作树无未提交改动。`.runtime`、数据库、附件、日志、虚拟环境和私有发布证据不进入 Git。
