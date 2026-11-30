# 基线问题记录：script_runner 过滤项目内 Python stdlib

> 本文件是工作区内部记录，不进入 `local-tools-portal` 仓库 PR。

## 现象
在 WSL/Jack 仓库任务分支 `codex/blacklake-process-export` 上复验时，唯一失败用例：

```
tests.test_script_manifest.ScriptManifestTestCase.test_runner_executes_target_order_check_with_project_venv_dependencies
```

`script_runner.main()` 返回 1，`result.json` 的 exception 为：

```
ModuleNotFoundError: No module named 'csv'
```

调用链：`script_runner.main() -> run_callable() -> import_module_from_verified_source()`，失败发生在 `Target订单核对.py` 顶层 `import csv`。

## 根因
- 项目固定 Python 运行时安装在仓库内：`.runtime/runtimes/python-3.11.16/`。
- `script_runner.py:418-443` 的 `verified_python_environment()` 只把 `site.getsitepackages()` 返回的 site-packages 视为可保留的项目内路径。
- 因此运行时的标准库目录 `.runtime/runtimes/python-3.11.16/lib/python3.11` 被当作“项目内不可信路径”从 `sys.path` 剔除。
- `csv` 是 Python 标准库且未在解释器启动时预加载，所以 `import csv` 找不到模块。
- BOM 用例使用 cli 子进程模式（`-I` 会重建完整 sys.path），不受影响；只有 callable 模式执行真实脚本时触发。

## 与本次 PR 的关系
本次 PR 仅包含 7 个文件：黑湖三表导出脚本、CLI 测试、adapter、registry、manifest 期望表、文档计数。验证结果：
- CLI 11/11 通过；
- docs consistency 17/17 通过；
- manifest 27/28 通过，唯一失败即上述用例；
- `test_current_approved_scripts_keep_ids_names_and_adapter_kinds` 通过；
- 脚本 help 正常、`git diff --check` 通过。

失败与本次 7 文件改动无关，属于项目公共安全边界的既有问题。

## 后续任务建议
- 按 `AGENTS.md:7` 与 `docs/developer_onboarding.md:102`，先与 Jack 对齐公共入口修改。
- 另开分支 `codex/fix-runtime-stdlib-syspath`：
  - 在 `script_runner.py` 中用 `sysconfig.get_path("stdlib"/"platstdlib")` 建立 stdlib 白名单；
  - 路径过滤条件改为：项目内且不属于 site-packages 或 stdlib 时才剔除；
  - 新增回归测试覆盖 callable 模式下标准库导入；
  - 重跑 `tests.test_script_manifest` 与 `deploy/run_local_checks.py` 相关模块。

## 本次 PR 的如实说明
不修改公共入口；PR 中注明该基线用例失败、根因、与本次改动无关，并说明另开任务处理。

## 黑湖实导
本地导出与样例一致；黑湖实导待 Jack/授权操作员在测试环境使用未占用产品号验证。
