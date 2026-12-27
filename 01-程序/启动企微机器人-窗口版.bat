@echo off
chcp 65001 >nul
title 企微机器人（前台运行 · 不要关这个窗口）
cd /d "%~dp0"

set "TRACE=%~dp0logs\_launch_trace.log"
set "PY=C:\Users\YourName\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
set "SRV=%~dp0src\aibot_server.py"

echo [%date% %time%] 启动器被执行 >> "%TRACE%"

echo ============================================
echo   企微机器人 · 前台运行
echo   （这个窗口要一直开着，关掉机器人就停）
echo ============================================
echo.

echo [1/3] 检查 Python 解释器...
if not exist "%PY%" (
    echo [错误] 找不到 Python：
    echo        %PY%
    echo [%date% %time%] 失败：找不到 python >> "%TRACE%"
    echo.
    pause
    exit /b 1
)
echo       OK: %PY%
echo [%date% %time%] python 存在 >> "%TRACE%"

echo [2/3] 清理残留锁...
if exist "%~dp0data\.aibot_running" del /q "%~dp0data\.aibot_running"
if exist "%~dp0data\.aibot_watchdog.pid" del /q "%~dp0data\.aibot_watchdog.pid"
echo       OK
echo [%date% %time%] 锁已清理 >> "%TRACE%"

echo [3/3] 启动机器人（下面开始滚日志，看到「订阅成功，开始收消息」就成了）...
echo.
echo [%date% %time%] 开始运行 server >> "%TRACE%"
"%PY%" "%SRV%"
set RC=%ERRORLEVEL%

echo.
echo ============================================
echo   机器人已退出（退出码 %RC%）
echo   如果是报错，把上面的内容截图发我
echo ============================================
echo [%date% %time%] server 退出 rc=%RC% >> "%TRACE%"
pause
