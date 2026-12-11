@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "data\tracker.pid" (
    set /p PID=<data\tracker.pid
    echo 正在停止 StockPulse 后台进程 (PID: %PID%)...
    taskkill /PID %PID% /F >nul 2>&1
    del /f /q data\tracker.pid >nul 2>&1
    echo 已停止后台监控服务。
) else (
    echo 未检测到运行中的后台 PID 文件 (data\tracker.pid)。
)
pause
