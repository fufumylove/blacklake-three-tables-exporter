property projectRoot : "/Users/jackchen/Documents/Playground/local-tools-portal"
property pythonBin : "/Users/jackchen/Documents/Playground/local-tools-portal/.venv/bin/python"
property controlScript : "/Users/jackchen/Documents/Playground/local-tools-portal/deploy/desktop_control.py"
property portalURL : "http://127.0.0.1:8765"

on run
	set promptText to "请选择要执行的操作。" & return & return & "启动本地服务：打开本机 8765 工具站。" & return & "更新到线上：把当前本地代码发布到服务器。" & return & "提交到 GitHub：AI 自动更新版本信息后提交并推送。"
	
	set actionChoices to {"启动本地服务", "更新到线上", "提交到 GitHub"}
	set selectionResult to choose from list actionChoices with title "阿拉秀智能工作台控制" with prompt promptText default items {"启动本地服务"} OK button name "执行" cancel button name "关闭"
	if selectionResult is false then
		return
	end if
	set buttonChoice to item 1 of selectionResult

	if buttonChoice is "启动本地服务" then
		my runInTerminal("start-local")
	else if buttonChoice is "更新到线上" then
		my runInTerminal("deploy-online")
	else if buttonChoice is "提交到 GitHub" then
		my runInTerminal("publish-github")
	end if
end run

on runInTerminal(actionName)
	set shellCommand to "cd " & quoted form of projectRoot & " && " & quoted form of pythonBin & " " & quoted form of controlScript & " " & actionName & "; status=$?; echo; echo '退出码：'${status}; echo '完成后可以关闭这个窗口。'; exit ${status}"
	tell application "Terminal"
		activate
		do script shellCommand
	end tell
end runInTerminal
