' 企微机器人 · 一键启动（双击运行，静默无窗口）
' 2026-10-26 创建
'
' 为什么需要手动双击：Agent 的沙箱环境里拉起的进程会在命令结束时被回收，
' 必须从你自己的桌面会话（资源管理器）启动，进程才会真正常驻。
' 双击一次即可 —— 之后由 60 秒看门狗看守，开机也会自动起来。
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\Users\YourName\WorkBuddy\yuqing\02-yuqing-v2"
sh.Run """C:\Users\YourName\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe"" ""C:\Users\YourName\WorkBuddy\yuqing\02-yuqing-v2\tools\aibot_keepalive.py"" --with-watchdog", 0, False
Set sh = Nothing
