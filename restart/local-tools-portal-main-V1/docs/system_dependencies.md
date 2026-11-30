# Office、PDF、OCR 与字体维护

## 2026-09-14 检查范围

工作台的文件转换依赖系统程序，不能只更新 requirements。维护覆盖 LibreOffice、Poppler、Tesseract、中英语言包和字体；Python 与 Node 的独立版本管理见 `runtime_maintenance.md`。

服务器使用 Alibaba Cloud Linux 3。LibreOffice 已从 `7.1.8.1-15.0.1.1.al8.1` 更新至发行版修补包 `7.1.8.1-15.0.1.2.al8.2`，对应 `ALINUX3-SA-2026:0189 / CVE-2026-4430`。来源：[阿里云镜像发布记录](https://www.alibabacloud.com/help/zh/alinux/product-overview/release-notes-for-alibaba-cloud-linux)。本次精确更新 14 个已安装的 LibreOffice 包，其他 RPM 不变；安装前保留旧包和哈希、验证 RPM 签名、通过模拟事务，更新后再次核对完整安装清单。

当日官方仓库未列出当前 Poppler、Tesseract 的可用更新，继续使用发行版维护版本：Poppler `20.11.0-14.0.1.al8`、Tesseract `4.1.1-2.al8`。服务器包含中英 OCR 语言包和 Noto CJK 字体。发行版会回移安全补丁，不能只凭上游大版本号判断是否缺修补。

## 实际输出门禁

`deploy/run_server_preflight.sh` 以实际服务用户执行以下检查，失败就阻止候选切换：

- DOCX、XLSX 实际转 PDF，中文与英文 OCR，PDF 工具链和字体可用性。
- `deploy/business_output_preflight.py` 用无业务隐私的合成样本检查 BTS 唛头、公式简化、采购入库和标签拆分。
- BTS 箱数为 10，打印区 A3:G13，紫色印刷高度说明保留，PDF 单页。
- 公式模板实际重算，无错误单元格；样本报价为 `9.77754233866667`。
- 入库样本保持数量 120、箱数 10；标签从 3 页正确选出对应编号的 2 页。

这组样本用于发现环境变化造成的结构、数值或版式退化，不代表向金蝶、黑湖或 Q8 提交业务单据的验收。PDF 文件哈希可能随生成时间变化；比对时还要检查页数、文字、公式结果和渲染图，而不是要求跨次生成的字节完全相同。

## 后续维护方法

先查官方发行版公告和当前安装包，再为确有必要的修补建立精确清单。旧包、安装日志与校验清单放在数据盘 `ops-backups/`；下载缓存、转换临时目录也放数据盘。升级前后运行同一输出样本；若业务输出退化，恢复保留的旧包并复验。不要把全系统升级、内核重启或替换到另一条 Office 大版本线夹带进普通工作台维护。
