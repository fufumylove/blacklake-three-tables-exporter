# 官网选品库 V1

独立 Flask 服务，入口 /selection/；不加载或发布工具站应用、Q8 或现有产品库代码。
受控源码范围：standalone/product-selection/ 下的 server.py、store.py、history.py、templates/、static/、test_selection.py、test_reuse.cjs、README.md、SCOPE.md、deploy.py。
服务器持久数据：/var/lib/local-tools-portal/website-selection；独立服务 website-selection，仅回环监听 8776。
内部正式员工账号登录；只读现有账号数据库；访客不允许访问。独立会话、CSRF、防暴力登录、图片解码与格式验证。
Keycode 选填，非空时唯一；其他产品字段可选。中英文字段分别编辑，不自动翻译或声称功能经过认证。
