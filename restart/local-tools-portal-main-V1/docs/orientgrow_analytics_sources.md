# 官网来源、地区和设备统计

2026-10-19：实现更新，发布状态以部署证据为准。

官网有效页面仍仅限首页和中英文产品、关于、展厅、联系；/tools 和 /designs 不计入。既有浏览记录保留，缺少地区和设备详情的历史行明确显示未采集，不根据新数据猜测旧访问。

首次访问显示中英双语同意选择，Cookie `og_statistics` 仅保存选择 180 天，无访客编号。只有明确接受后才上报；页脚可撤回，DNT/GPC 优先。旧缓存客户端没有 consent=statistics-v1 的请求不落库。匿名访客继续按日摘要估算，不保存原始 IP、完整 User-Agent、精确位置或个人设备名。拒绝不影响网页功能。

来源由浏览器 referrer 域名或白名单 utm_source 识别，不保存任意查询字段。预设标记：google、baidu、bing、wechat、xiaohongshu、douyin、facebook、instagram、linkedin、x、email、newsletter、qr、catalog。标记是链接声明，不证明实际使用应用。站内 SPA 导航沿用加载时来源，整页重开使用浏览器新信息。空来源保持“直接访问或来源隐藏”，不假称已识别。

地区库使用 DB-IP City Lite，CC BY 4.0；后台及同意说明保留 https://db-ip.com 链接。部署时将下载 CSV.gz 经 deploy/build_corporate_geoip.py 校验解压后 SHA1、IPv4/IPv6 范围及 SQLite 完整性，再放到运行目录 auth/geoip/city.sqlite。离线查询不向第三方发送访客 IP，不保存经纬度。资料库缺失或查询失败只影响地区显示，不影响统计入库。城市名称使用供应商原文，VPN/代理会影响准确性。当前使用 2026-10 月资料，未设置自动更新任务。

新增独立 view_context 表，原 views 九列和原记录不改；初始化可重复执行，回退旧代码仍能正常写入。来源导出沿用管理员权限和日期范围，防止表格公式注入。报表新增渠道、来源依据、国家/城市、浏览器、操作系统和设备类别。详细卡片分母为同意后的详细记录，页面来源卡片仍使用全部历史 PV。

发布需先完成后台，再发官网静态组合包；后者必须使用 npm run build:company，保留 /designs 五方案。不可用旧的仅官网构建覆盖组合包。所有后台源文件只通过冻结候选发布，资料库置于数据盘独立运行目录。
