# Windows 唛头独立程序

四个独立 EXE 名称与网站目录一致：唛头生成、柬埔寨唛头生成、柬埔寨圣诞唛头生成、040部门圣诞唛头。

## 构建方式

使用 Windows x86 Python 3.4.4、Tcl/Tk 8.6、openpyxl 2.5.14、xlrd 1.2.0、et_xmlfile 1.0.1、jdcal 1.4.1，程序和模板压缩进 CAB，再嵌入原生 Win32 启动器。启动器只导入 XP 已有的 KERNEL32、USER32、SETUPAPI 接口，没有 Go、.NET、UCRT 或外部 Python 安装依赖。进程结束后清理本次释放的临时目录。第三方许可也内置在 EXE 中。

这是面向 XP SP3 x86、XP SP2 x64、Windows 7 及更新 x86/x64 系统的构建目标，尚未在 Windows 真机或虚拟机中执行。用户已要求先完成打包，稍后自行进行 Windows 测试。PE 类型、子系统版本和依赖检查不能代替实机验证。

业务代码从正式目录 `processors/mark_tools.py` 机械转换到 Python 3.4 语法；处理器原文件不修改。兼容层补齐旧 pathlib 的接口，并按新版 openpyxl 的边框传播方式保留合并区域边框。四套业务输入、市场判断、红色行匹配、输出命名均复用网站代码。每个 EXE 仅包含对应模板。

输入支持 `.xls / .xlsx / .xlsm / .xltx / .xltm`，输出仍为 `.xlsx`。旧版二进制 XLS 由 `xls_reader.py` 读取值，在私有临时目录转换成 XLSX，再交给原处理器；原始文件不修改。保留工作表名称、顺序、活动表、文本编号、1900/1904 日期和已保存的公式结果。输入表的样式不参与生成，输出样式来自内置模板。公式不重新计算，使用前应在 Excel 或 WPS 中计算并保存；带打开密码的文件和改名为 XLS 的 HTML 表格会显示提示。

## 本地复现

临时构建目录为项目下 `.runtime/windows-mark-build`，不会打包该目录内的业务运行数据。

1. 从 Python 官方下载 `https://www.python.org/ftp/python/3.4.4/python-3.4.4.msi`，放到构建目录的 `downloads`。官方 MD5 为 `e96268f7042d2a3d14f7e23b2535738b`。
2. 使用 `msiextract` 解压到构建目录的 `python344`。
3. 从 PyPI 下载固定版本 openpyxl、et_xmlfile、jdcal、xlrd，校验 PyPI 返回的 SHA-256，将包放到 `legacy_site`。只需要纯 Python 包。`xlrd-1.2.0-py2.py3-none-any.whl` 的 SHA-256 为 `e551fb498759fa3a5384a94ccd4c3c02eb7c00ea424426e212ac0c57be9dfbde`；不要使用已经停止支持 Python 3.4 的 xlrd 2.x。
4. 准备 Zig 0.13.0、LLVM 的 `llvm-rc`、`gcab`。构建 Python 需要 Pillow 和 pefile。
5. 验证环境的 `builddeps` 另放 xlwt 1.3.0，仅用于编写真实 BIFF8 测试文件，不打包进 EXE。`python desktop/mark_tools/verify.py` 比较网站处理器与兼容版：四套模板，每套默认命名和自定义命名，原有 XLSX 输入 32 份输出，加两种日期系统的 XLS 输入 64 份输出，共 96 份；比较内容、字体、边框、填充、对齐、行列尺寸、合并区域及打印设置。另外验证公式缓存、前导零编号、中文路径、第二张活动表、日期时间、布尔和错误值、缺字段提示、无效输入和不覆盖源文件。
6. `python desktop/mark_tools/build.py --output <输出目录>` 生成四个 EXE。
7. 从四个 EXE 的 RCDATA 回读 CAB，核对与构建 CAB 的字节一致，并解压逐文件校验。

构建、验证清单分别保存在构建目录的 `build-manifest.json`、`verification-report.json`、`runtime-imports.json`。这些文件记录本地构建证据，不表示 Windows 运行成功。

## 依赖资料

- [Python 3.4.4 官方 Windows 发行文件](https://www.python.org/downloads/release/python-344/)
- [openpyxl 2.5 文档与支持版本](https://openpyxl.readthedocs.io/en/2.5/)
- [xlrd 1.2.0：支持 Python 3.4 的旧版 Excel 读取组件](https://pypi.org/project/xlrd/1.2.0/)
- [Microsoft：CAB 解压回调与 XP 支持](https://learn.microsoft.com/en-us/windows/win32/setupapi/spfilenotify-fileincabinet)

Windows 实测待核对：双击启动、中文路径选取、所有四种工具各生成一批、打开结果目录、重复运行、关闭后的临时目录清理，以及 XP / Win7 / 新版 Windows 的实际结果。
