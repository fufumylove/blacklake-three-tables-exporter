# 脚本工具审核清单

`tool_library/script_registry.json` 是脚本工具的执行许可清单，不再只是显示名称和部门配置。
把 `.py` / `.pyw` 文件放进 `tool_library/scripts` **不会**自动获得页面或执行入口；只有校验通过且显式启用的清单项才会进入脚本目录。

## 清单字段

- `schema_version`：当前固定为 `1`。
- `scripts`：以脚本根目录内的 POSIX 相对路径为键。
- `enabled`：必须是布尔值；只有 `true` 才批准进入目录。
- `sha256`：审核过的脚本内容校验和，必须是 64 位小写十六进制。
- `adapter_kind`：审核确认的适配类型，只能是 `existing_tool`、`callable`、`cli`、`dialog_auto`、`raw_host` 或 `support_only`。
- `dependencies`：可选的本地 Python 依赖路径数组。每个依赖都必须是同一份清单中已启用、已绑定 `sha256` 的条目；依赖会递归校验，路径越界、非规范路径、符号链接、内容漂移、漏报或循环都会 fail closed。导入 `pkg.sub` 时，存在的每一级 `pkg/__init__.py` 也必须显式登记。
- `department`、`subsection`、`display_name`：可选的目录展示信息。

路径必须位于 `tool_library/scripts` 内，必须是唯一规范的 POSIX 相对路径，不能包含绝对路径、`..`、重复 `/` 或符号链接。文件内容改变、适配类型改变、清单缺失或清单格式错误时，相关脚本会 fail closed，不出现在站点里，也不能由 `script_runner.py` 执行。运行器把入口和完整依赖闭包的已核验源码字节写入私有只读快照树，再只从该树执行和导入；校验后原仓库文件发生变化也不会改变本次执行。没有 `__init__.py` 的 namespace package 会在快照中获得固定的空边界，运行前同时清理完整父级/子级模块名，防止预载 `sys.modules` 或后续 `sys.path` 目录把已审核子模块重定向到外部代码。隔离的 bytecode cache 同时保证仓库中遗留或伪造的 `__pycache__` / `.pyc` 不会成为执行来源。

清单按一个完整的安全边界执行：只要任一清单项、依赖边或校验和有错误，`script_runner.py` 就拒绝从这份清单运行任何入口，避免“隐藏坏项、继续运行好项”绕过依赖审核。脚本目录数据仍会把校验错误放进 `manifest_errors`，便于管理员定位。

## 新增或修改脚本

1. 先审查脚本、所有本地 Python 依赖和包初始化文件、输入输出、文件访问及外部调用；不要先启用。动态 `importlib` / `runpy` 加载（包括常见别名）也必须使用可静态确认的模块名，或显式登记依赖并使用从 `__file__` 派生的 `.py` / `.pyw` 路径，以便运行器重定向到已核验快照；无法静态确认的动态名称、bytecode 和伪装成无扩展名资源的 Python 载荷都会被拒绝。
2. 在 `script_adapters.py` 明确配置适配器。确需 `raw_host` 时，必须在清单中明确写出 `adapter_kind: "raw_host"`。
3. 计算审核版本的校验和：

   ```bash
   shasum -a 256 "tool_library/scripts/相对路径.py"
   ```

4. 在 `script_registry.json` 增加或更新同路径清单项，填写校验和、适配类型和展示信息，审核通过后才将 `enabled` 设为 `true`。
5. 只读校验清单：

   ```bash
   python3 script_manifest.py
   ```

6. 运行脚本清单回归测试和完整测试。不要用自动改写校验和的命令替代人工审核。

临时下线脚本时可将 `enabled` 改为 `false`；永久移除脚本时应同时移除脚本文件和对应清单项。
