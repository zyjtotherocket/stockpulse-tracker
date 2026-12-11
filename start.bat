@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==========================================
echo  StockPulse 美股 & 日股实时追踪器 启动中...
echo  Web 控制台: http://127.0.0.1:8765
echo  按 Ctrl+C 停止服务
echo ==========================================
if exist ".venv\Scripts\python.exe" (
    start "" http://127.0.0.1:8765
    ".venv\Scripts\python.exe" run.py
) else (
    echo [错误] 未找到 .venv 虚拟环境，请先运行 pip install -r requirements.txt
    pause
)
