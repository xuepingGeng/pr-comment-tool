@echo off
chcp 65001 >nul 2>&1
title PR评论导出分析工具
cd /d "%~dp0"
echo ============================================
echo   PR评论导出分析工具 - 正在启动...
echo ============================================
echo.
python main.py --web-only --host 0.0.0.0 --port 8080
pause
