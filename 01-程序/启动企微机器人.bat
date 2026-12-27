@echo off
chcp 65001 >nul
title 企微机器人 - 启动与自检
cd /d "%~dp0"

set "PY=C:\Users\YourName\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
set "ROOT=%~dp0"

echo ============================================
echo    企微机器人 启动与自检
echo ============================================
echo.

echo [1/5] 检查 Python 与依赖 ...
if not exist "%PY%" (
    echo   [错误] 找不到 python.exe：
    echo   %PY%
    echo.
    pause
    exit /b 1
)
"%PY%" -c "import websockets, requests" 2>nul
if errorlevel 1 (
    echo   [错误] 缺少依赖 websockets / requests
    echo   修复命令：
    echo   "%PY%" -m pip install websockets requests -i https://mirrors.aliyun.com/pypi/simple/
    echo.
    pause
    exit /b 1
)
echo   OK
echo.

echo [2/5] 启动 机器人 + 看门狗 ...
"%PY%" "%ROOT%tools\aibot_keepalive.py" --with-watchdog
echo.

echo [3/5] 等 6 秒，确认进程真的活着 ...
timeout /t 6 /nobreak >nul
"%PY%" "%ROOT%tools\aibot_selfcheck.py"
set "SELFCHECK=%errorlevel%"
echo.

echo [4/5] 当前日志（logs\aibot.log 最后 12 行）...
"%PY%" -c "import pathlib;p=pathlib.Path(r'%ROOT%logs\aibot.log');print('\n'.join(p.read_text(encoding='utf-8',errors='replace').splitlines()[-12:]) if p.exists() else '(还没有日志)')"
echo.

echo [5/5] 结论 ...
if "%SELFCHECK%"=="0" (
    echo   ✅ 启动成功，机器人已在后台运行
) else (
    echo   ❌ 启动失败，机器人没活下来
    echo.
    echo   按下面顺序排查：
    echo   1. 看上面第 4 步的日志里有没有「订阅成功，开始收消息」
    echo   2. 企微后台「智能机器人 - API 模式」必须选「长连接」
    echo      选成「接收消息回调地址」的话，长连接收不到任何消息
    echo   3. 机器人是否已经拉进群
    echo   4. 把第 4 步的日志截图发我
)
echo.

echo ============================================
echo   这个窗口可以直接关掉。
echo   成功启动后机器人会一直在后台跑，每 60 秒被看门狗体检一次。
echo ============================================
echo.
pause
