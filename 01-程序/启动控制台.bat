@echo off
chcp 65001 >nul
title 舆情监测控制台
cd /d %~dp0
echo.
echo   正在启动舆情监测控制台...
echo   浏览器会自动打开 http://127.0.0.1:8848/
echo   关闭这个窗口就停止控制台。
echo.
python tools\panel_server.py --port 8848 --open
echo.
echo   控制台已停止。按任意键关闭窗口。
pause >nul
