# 共享脚本与种子资源接入层

`tool_library/` 是工具站的 legacy/shared script 接入层和种子资源目录，不是正式工具的唯一事实源。正式网页工具以 `catalog/official_tools.py` 为准，页面渲染归属以 `catalog/renderers.py` 为准。

## 目录结构

- `scripts/`
  放经过审核、可能由工具站复用或包装的业务脚本；放入目录本身不代表获得执行权限。
- `programs/`
  放准备公开给别人下载的程序安装包或压缩包。
- `data/`
  放可随代码发布的种子模板；线上真实数据和可变模板应位于 runtime。
- `script_registry.json`
  记录允许执行的脚本、SHA-256、适配器类型和显式依赖。未登记、哈希不匹配或依赖闭包不完整时必须 fail closed。

## 使用原则

- 新增正式网页工具时，优先在 `processors/`、`portal_tools/<feature>/`、`templates/` 和 `catalog/` 建立完整入口，不要把本目录当成所有工具的总目录。
- 新增共享脚本时，必须同时更新 `script_registry.json`，声明适配器和全部源码依赖，刷新哈希并通过 `tests/test_script_manifest.py`。
- `existing_tool` 脚本由正式工具接管；工资拆分等 `subsection` 脚本只作为内部步骤，不应重复显示为独立入口。
- `data/` 只能作为初始化种子，不能覆盖 `.runtime/` 或 `/var/lib/local-tools-portal/` 中的真实持久数据。
- 不想分享或不应由服务器执行的脚本，不要放入这里，也不要登记到 Manifest。
