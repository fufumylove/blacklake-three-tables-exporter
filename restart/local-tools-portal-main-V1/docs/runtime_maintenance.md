# 工具站运行环境与候选发布

## 固定版本与安装锁

Python 由 `.python-version` 固定为 3.11.16；Node 由 `.node-version` 固定为 24.21.0（24 LTS）。`deploy/runtime-distributions.json` 记录 Mac arm64 / Linux x86_64 发行包及 SHA-256；安装器只写独立版本目录，不替换系统解释器。

本地发行包安装到 `.runtime/runtimes/`，服务器安装到 `/opt/local-tools-portal.runtimes/`；服务器缓存必须在已挂载的数据盘 `/var/lib/local-tools-portal/cache/runtime-distributions/`。先运行 `deploy/install_project_runtimes.py --prefix <目录> --cache <缓存目录>`，再建立独立环境、验证后切换，保留旧环境供回滚。

- `requirements.in`：直接依赖输入。
- `requirements.txt`：经审查的完整精确版本清单；`requirements-server.txt` 继续引用它。
- `requirements-hashed.txt`：用于实际安装的双平台 wheel 哈希锁。
- `requirements-tooling.txt`：独立的 pip / setuptools 版本与 wheel 哈希锁。

修改版本清单后，用项目 Python 执行 `deploy/lock_runtime_dependencies.py`。生成器分别解析 Mac arm64（macOS 12 或更高）和 Linux x86_64 的 Python 3.11 wheel，并要求两个平台的完整依赖闭包与版本清单一致。安装使用 `--no-deps --require-hashes --only-binary=:all:`；依赖检查同时验证哈希锁对应版本、导入、完整闭包、额外包和 `pip check`。不要为追求最新而跨 Python、SDK 或数据模型大版本升级。

## 验证与切换

测试只走 `.venv/bin/python deploy/run_local_checks.py`，按需在其后指定测试模块。入口在应用导入前创建测试目录并隔离真实凭据、sender 模式和通知开关；Node 检查和子进程使用同一固定版本。Office/PDF/OCR、四类合成业务输出与真实 Gunicorn 门禁继续由 `deploy/run_server_preflight.sh` 执行。

新环境验收通过后才切换本地 `.venv`；启动脚本发现旧 Python 时停止并说明升级步骤，不删除旧环境。服务器候选在最终 release 路径内建立 `.venv`，从独立版本目录选择符合 pin 的 Python，通过全部服务用户预检后才原子切换 current。回滚保留旧 release 及其解释器。

## 唯一日常发布入口

1. 对正式线上 current 建立只读源码清单，保留 release ID、权限、大小、SHA-256 和完整回滚版本。
2. 独立候选包含 `source/` 与私有 `evidence/`，只叠加已经完成的明确文件清单；候选元数据绑定基线和所有增删改路径。
3. 用项目 Python 执行 `deploy/update_from_runtime.py --candidate-root <绝对路径> --dry-run`。它先校验本地候选，再只读核对线上 current、全量基线哈希及服务状态；差异会阻止发布。
4. 去掉 `--dry-run`，可加 `--release-id <编号>`。仅 `source/` 交付给持久发布任务，任务在锁内再次校验基线和候选。
5. 断线后先运行 `deploy/update_from_runtime.py --status <编号>`，以持久任务结果判断成功；不要凭本地进程退出或网络超时重复发布。
6. 独立核对线上源码、依赖、数据库、定时任务、健康接口、登录和目标业务输出，记录验收证据。

连接信息来自私有 `.runtime/agent_bootstrap.json` 的 `candidate_deploy` 字段。兼容迁移只读取旧包装脚本中的白名单字面量，不执行脚本。不把凭据写进此文档，不对运行中的不可变目录做文件替换。

系统软件修补及输出基线见 `system_dependencies.md`。运行记录的新分类只用于新事件；历史未知版本和验收标记不自动猜测或回填。
