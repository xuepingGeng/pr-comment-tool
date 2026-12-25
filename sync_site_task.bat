@echo off
rem ============================================
rem PR comment dashboard - daily auto sync (scheduled task, non-interactive)
rem flow: build snapshot from local cache - commit data files - push to GitHub
rem log: output/sync_task.log (UTF-8 from python + ASCII status lines)
rem ============================================
cd /d "%~dp0"

set "LOGFILE=output\sync_task.log"
set "TS="
for /f "delims=" %%i in ('powershell -NoProfile -Command "Get-Date -Format 'yyyy-MM-dd HH:mm:ss'"') do set "TS=%%i"
if not defined TS set "TS=%date% %time%"

echo ===== %TS% ===== >> "%LOGFILE%"

rem 1) build snapshot from local cache
python build_static.py >> "%LOGFILE%" 2>&1
if errorlevel 1 (
  echo [%TS%] [FAIL] build_static.py failed >> "%LOGFILE%"
  exit /b 1
)

rem 2) commit data files only (skip push if no change)
git add docs/data.json output/auto_cache.json >> "%LOGFILE%" 2>&1
git diff --cached --quiet HEAD -- docs/data.json output/auto_cache.json
if not errorlevel 1 (
  echo [%TS%] [OK] no change, skip push >> "%LOGFILE%"
  exit /b 0
)
git commit -m "data: daily auto sync" -- docs/data.json output/auto_cache.json >> "%LOGFILE%" 2>&1
if errorlevel 1 (
  echo [%TS%] [FAIL] git commit failed >> "%LOGFILE%"
  exit /b 1
)

rem 3) push
git push origin main >> "%LOGFILE%" 2>&1
if errorlevel 1 (
  echo [%TS%] [FAIL] git push failed ^(network or credential issue, retry next run^) >> "%LOGFILE%"
  exit /b 1
)
echo [%TS%] [OK] pushed to GitHub, Pages will update in ~2 min >> "%LOGFILE%"
exit /b 0
