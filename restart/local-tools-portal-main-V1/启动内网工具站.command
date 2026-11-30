#!/bin/zsh
cd "/Users/jackchen/Documents/Playground/local-tools-portal" || exit 1

./管理内网工具站.sh restart || exit 1
echo ""
echo "本地工具站已启动：http://127.0.0.1:8765"
echo "可以关闭这个窗口，网站会继续在后台运行。"
read -r "?按回车关闭窗口..."
