@echo off
rem PR评论导出工具 常驻服务启动脚本（开机自启计划任务调用）
cd /d "%~dp0"
"C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe" -m uvicorn web_app:app --host 0.0.0.0 --port 8080 --log-level warning >> output\service.log 2>&1
